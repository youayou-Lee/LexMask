"""Issue#75 agent_md 类型契约与配置项。"""
from app.core.config import Settings
from app.services.agent_md_types import AgentMdTask, MappingItem, Seg, TaskState


def test_settings_defaults():
    # 断言「声明默认值」而非运行时实例值：settings 会加载 backend/.env 与环境变量，
    # 断言实例值会让本测试随本机配置漂移（Issue#372 环节一）。
    fields = Settings.model_fields
    assert fields["MINERU_API_BASE_URL"].default == "http://127.0.0.1:16581"
    assert fields["MINERU_TASK_TIMEOUT"].default == 7200.0
    assert fields["AGENT_MD_CHUNK_CHARS"].default == 6000


def test_task_initial_state():
    t = AgentMdTask(task_id="t1", state=TaskState.UPLOADED)
    assert t.state == TaskState.UPLOADED
    assert t.mapping == [] and t.segs == [] and t.warnings == []
    assert t.output_file_id is None


def test_seg_sources():
    assert Seg(text="x", page_idx=0, source="text").source == "text"
    assert Seg(text="[公章]", page_idx=0, source="sentinel").text == "[公章]"


def test_mapping_item_defaults():
    m = MappingItem(id="e1", original_text="王小明", entity_type="PERSON", replacement="[人名_1]")
    assert m.excluded is False
