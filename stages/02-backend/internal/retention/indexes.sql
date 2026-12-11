-- Catalog-only: no payload access, index creation, or migration side effects.
WITH candidates AS (
 SELECT c.relname AS index_name, pg_relation_size(c.oid) AS bytes,
        ARRAY(SELECT a.attname::text
              FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum,ord)
              JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
              ORDER BY k.ord) AS keys,
        pg_get_expr(i.indpred,i.indrelid) AS predicate,
        i.indoption[0] AS opt0,i.indoption[1] AS opt1,i.indoption[2] AS opt2
 FROM pg_index i
 JOIN pg_class c ON c.oid=i.indexrelid
 JOIN pg_am am ON am.oid=c.relam
 WHERE i.indrelid='telemetry_inbox'::regclass
   AND am.amname='btree' AND i.indisvalid AND i.indisready AND i.indislive
   AND NOT i.indcheckxmin AND i.indexprs IS NULL AND i.indnatts=i.indnkeyatts
   AND NOT EXISTS (
     SELECT 1 FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum,ord)
     JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
     JOIN pg_opclass op ON op.oid=i.indclass[(k.ord-1)::int]
     WHERE NOT op.opcdefault OR op.opcintype<>a.atttypid
        OR i.indcollation[(k.ord-1)::int]<>a.attcollation
   )
), matches AS (
 SELECT 'terminal_time' AS role,index_name,bytes FROM candidates
 WHERE keys=ARRAY['processed_at','id'] AND opt0=0 AND opt1=0
   AND predicate='(business_state = ANY (ARRAY[''success''::text, ''quarantined''::text]))'
 UNION ALL
 SELECT 'device_day',index_name,bytes FROM candidates
 WHERE keys=ARRAY['device_id','ts_ms','id'] AND predicate IS NULL
   AND opt0=0 AND opt1=0 AND opt2=0
 UNION ALL
 SELECT 'device_cursor',index_name,bytes FROM candidates
 WHERE keys=ARRAY['device_id','id'] AND predicate IS NULL
   AND opt0 IN (0,3) AND opt1 IN (0,3)
   -- Queries fix device_id and order/range on non-null id. B-tree backward
   -- scans therefore support the existing (device_id,id DESC) index as well.
   AND (SELECT count(*)=2 FROM pg_attribute
        WHERE attrelid='telemetry_inbox'::regclass
          AND attname IN ('device_id','id') AND attnotnull AND NOT attisdropped)
)
SELECT role,index_name,bytes FROM matches ORDER BY role,bytes,index_name
