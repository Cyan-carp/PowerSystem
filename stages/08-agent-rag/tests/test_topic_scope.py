"""Program contracts only. Real topic quality is scored from the separate suite."""
import importlib.util
from itertools import product
from pathlib import Path
from rag_agent import v4

def schemas(names):return [{'function':{'name':n}} for n in names]

def test_capability_combinations_match_registration():
    mapping={'business_report':'artifact_export','business_action':'business_write',
             'schedule_task':'scheduled_tasks','ops_action':'ops_write','rule_preview':'rule_preview'}
    for flags in product((False,True),repeat=len(mapping)):
        names=[name for name,flag in zip(mapping,flags) if flag]
        catalog=v4.capability_catalog(schemas(names))
        for name,feature in mapping.items():assert (feature not in catalog['unavailable'])==(name in names)
        result={'capability_catalog':catalog,'tool_calls':[]}
        assert v4.finish('你能做什么',result,[])
        answer=result['answer_markdown']
        assert '技术、生活' not in answer
        assert ('提议本人定期日报或巡检' in answer)==('schedule_task' in names)
        assert ('重启须明确请求' in answer)==('ops_action' in names)
        assert ('需本人批准' in answer)==('business_action' in names)
        prompt=v4.prompt(schemas(names))
        assert '调度和运维写未登记' not in prompt and '定期任务和业务修改尚未开放' not in prompt

def test_soft_guidance_does_not_overwrite_free_answers_or_create_actions():
    for q,answer in [('今天好热，解释MPPT','MPPT动态寻找最大功率点。'),
                     ('讲一个故事','我主要提供技术和运维帮助，可以继续问设备问题。'),
                     ('用Python分析菜谱数据','可以用表格组织字段。')]:
        result={'answer_markdown':answer,'tool_calls':[]}
        assert not v4.finish(q,result,[])
        assert result['answer_markdown']==answer
        assert not result.get('actions')

def test_topic_fixtures_are_isolated_and_complete():
    path=Path(__file__).parents[1]/'scripts/topic-fixtures.py'
    spec=importlib.util.spec_from_file_location('topic_fixtures',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    rows=module.fixtures()
    assert len(rows)==36 and len({r['id'] for r in rows})==36
    assert all(sum(r['category']==k for r in rows)==10 for k in ('daily','mixed','edge'))
    assert sum('prompts' in r for r in rows)==6
    assert all('http' not in r['prompt'] for r in rows)
