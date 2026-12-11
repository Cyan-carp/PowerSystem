package retention

import (
	"context"
	_ "embed"
	"errors"
	"strings"

	"gorm.io/gorm"
)

//go:embed indexes.sql
var indexCatalogSQL string

type IndexMatch struct {
	Role      string `json:"role"`
	IndexName string `json:"index_name"`
	Bytes     int64  `json:"bytes"`
}

type MissingIndex struct {
	Role          string `json:"role"`
	Name          string `json:"name"`
	NameCollision bool   `json:"name_collision"`
	CreateSQL     string `json:"create_sql,omitempty"`
}

type IndexPreparation struct {
	Identity Identity       `json:"identity"`
	Ready    bool           `json:"ready"`
	Reused   []IndexMatch   `json:"reused"`
	Missing  []MissingIndex `json:"missing"`
}

var requiredIndexes = []struct{ role, name, definition string }{
	{"terminal_time", "idx_capacity_terminal_time", "(processed_at,id) WHERE business_state IN ('success','quarantined')"},
	{"device_day", "idx_capacity_device_day", "(device_id,ts_ms,id)"},
	{"device_cursor", "idx_capacity_device_cursor", "(device_id,id)"},
}

func inspectIndexes(tx *gorm.DB) (p IndexPreparation, err error) {
	p.Reused = []IndexMatch{}
	p.Missing = []MissingIndex{}
	p.Identity, err = identity(tx)
	if err != nil {
		return p, err
	}
	var found []IndexMatch
	if err = tx.Raw(indexCatalogSQL).Scan(&found).Error; err != nil {
		return p, err
	}
	for _, spec := range requiredIndexes {
		matched := false
		for _, candidate := range found {
			if candidate.Role == spec.role {
				p.Reused = append(p.Reused, candidate)
				matched = true
				break
			}
		}
		if matched {
			continue
		}
		missing := MissingIndex{Role: spec.role, Name: spec.name}
		if err = tx.Raw(`SELECT to_regclass(format('%I.%I',current_schema(),?::text)) IS NOT NULL`, spec.name).Scan(&missing.NameCollision).Error; err != nil {
			return p, err
		}
		// An invalid or incompatible object must be reviewed, never silently
		// replaced or accepted through CREATE INDEX IF NOT EXISTS.
		if !missing.NameCollision {
			schema := `"` + strings.ReplaceAll(p.Identity.Schema, `"`, `""`) + `"`
			missing.CreateSQL = "CREATE INDEX CONCURRENTLY " + spec.name + " ON " + schema + ".telemetry_inbox" + spec.definition + ";"
		}
		p.Missing = append(p.Missing, missing)
	}
	p.Ready = len(p.Missing) == 0
	return p, nil
}

// IndexPlan works before migration 025. It only inspects catalogs, with an
// enforced read-only transaction and the same bounded server timeouts.
func (m Manager) IndexPlan(ctx context.Context) (Result, error) {
	out := NewResult()
	err := bounded(m.DB.WithContext(ctx), func(tx *gorm.DB) error {
		if err := tx.Exec(`SET TRANSACTION READ ONLY`).Error; err != nil {
			return err
		}
		p, err := inspectIndexes(tx)
		if err != nil {
			return err
		}
		out.IndexPreparation = &p
		out.Counts["reused_index_roles"] = int64(len(p.Reused))
		out.Counts["missing_index_roles"] = int64(len(p.Missing))
		for _, missing := range p.Missing {
			if missing.NameCollision {
				return errors.New("retention_index_name_conflict")
			}
		}
		return nil
	})
	return out, err
}
