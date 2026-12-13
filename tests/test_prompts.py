from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from batondesk.prompts.registry import PromptError, PromptRegistry
from batondesk.settings import REPO_ROOT


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    target = tmp_path / "prompts"
    shutil.copytree(REPO_ROOT / "prompts", target)
    return target


def test_registry_loads_every_kind(prompts: PromptRegistry) -> None:
    for kind in ("agent", "grounding", "resolution"):
        version = prompts.get(kind)  # type: ignore[arg-type]
        assert version.kind == kind and version.system and len(version.sha256) == 64
    with pytest.raises(PromptError):
        prompts.get("agent", "agent-v999")
    with pytest.raises(PromptError):
        prompts.get("agent", "grounding-v1")


def test_repository_prompts_match_their_lock(prompts: PromptRegistry) -> None:
    assert prompts.check_lock() == [], "잠긴 프롬프트 버전은 고치지 말고 새 버전을 만든다"


def test_lock_detects_an_edited_version(copy: Path) -> None:
    PromptRegistry(copy).write_lock()
    path = copy / "agent" / "v1.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("정중하고 간결하게", "길고 장황하게"), encoding="utf-8")
    problems = PromptRegistry(copy).check_lock()
    assert len(problems) == 1 and problems[0].startswith("agent-v1")


def test_lock_keeps_existing_hashes(copy: Path) -> None:
    (copy / "LOCK.json").unlink(missing_ok=True)
    registry = PromptRegistry(copy)
    first = registry.write_lock(["agent-v1"])
    assert first == {"agent-v1": registry.get("agent", "agent-v1").sha256}
    assert set(registry.write_lock()) >= {"agent-v1", "grounding-v1", "resolution-v1"}


def test_id_must_match_the_file_name(copy: Path) -> None:
    path = copy / "agent" / "v1.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("id: agent-v1", "id: agent-v7"), encoding="utf-8")
    with pytest.raises(PromptError, match="id 는"):
        PromptRegistry(copy)


def test_manifest_must_point_at_an_existing_version(copy: Path) -> None:
    (copy / "manifest.yaml").write_text(
        "active:\n  agent: agent-v999\n  grounding: grounding-v1\n  resolution: resolution-v1\n", encoding="utf-8"
    )
    with pytest.raises(PromptError, match=r"active\.agent"):
        PromptRegistry(copy)


def test_later_versions_must_say_what_changed(copy: Path) -> None:
    v1 = (copy / "agent" / "v1.yaml").read_text(encoding="utf-8")
    (copy / "agent" / "v2.yaml").write_text(v1.replace("id: agent-v1", "id: agent-v2"), encoding="utf-8")
    with pytest.raises(PromptError, match="changes"):
        PromptRegistry(copy)


def test_options_are_part_of_the_locked_content(copy: Path) -> None:
    registry = PromptRegistry(copy)
    v4, v5 = registry.get("grounding", "grounding-v4"), registry.get("grounding", "grounding-v5")
    assert v4.options == {} and v5.options == {"reason_before_label": True, "calendar": True}
    # 옵션이 없는 버전의 해시는 옵션을 넣기 전과 같아야 한다(잠금 파일이 그대로 맞는다).
    assert registry.read_lock()["grounding-v4"] == v4.sha256
    path = copy / "grounding" / "v5.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("calendar: true", "calendar: false"), encoding="utf-8")
    problems = PromptRegistry(copy).check_lock()
    assert len(problems) == 1 and problems[0].startswith("grounding-v5"), "옵션만 바꿔도 잠긴 버전이 바뀐 것이다"


@pytest.mark.parametrize(
    ("options", "message"),
    [("options:\n  calender: true\n", "모르는 옵션"), ("options:\n  calendar: 'yes'\n", "bool"), ("options: [calendar]\n", "키-값")],
)
def test_unknown_or_mistyped_options_are_rejected(copy: Path, options: str, message: str) -> None:
    path = copy / "agent" / "v1.yaml"
    path.write_text(options + path.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(PromptError, match=message):
        PromptRegistry(copy)


def test_v11_only_adds_one_sentence_to_each_action_line(prompts: PromptRegistry) -> None:
    """v11 은 "action 고르기"의 answer 줄과 ask 줄에 한 문장씩 더했을 뿐이다. 다른 줄과 도구 설명은 v10 과 같다."""
    old, new = prompts.get("agent", "agent-v10"), prompts.get("agent", "agent-v11")
    changed = [(a, b) for a, b in zip(old.system.splitlines(), new.system.splitlines(), strict=True) if a != b]
    assert [a.split(":")[0].strip() for a, _ in changed] == ["- answer", "- ask"]
    assert all(b.startswith(a) for a, b in changed), "있던 문장은 그대로 두고 뒤에 더했다"
    assert "끝에 주문번호를 물었더라도 answer 입니다." in changed[0][1]
    assert "어느 주문인지 몰라서 되묻는 경우" in changed[1][1]
    assert new.tool_descriptions == old.tool_descriptions


def test_v12_only_adds_to_step_three(prompts: PromptRegistry) -> None:
    """v12 는 "일하는 순서" 3번 뒤에 문장을 더했을 뿐이다. 다른 줄과 도구 설명은 v11 과 같다."""
    old, new = prompts.get("agent", "agent-v11"), prompts.get("agent", "agent-v12")
    changed = [(a, b) for a, b in zip(old.system.splitlines(), new.system.splitlines(), strict=True) if a != b]
    assert len(changed) == 1 and changed[0][0].startswith("3. 특정 주문에 관한 일이면")
    assert changed[0][1].startswith(changed[0][0]), "있던 문장은 그대로 두고 뒤에 더했다"
    assert "list_my_orders 로 그 주문을 먼저 찾습니다" in changed[0][1] and "정책 질문" in changed[0][1]
    assert new.tool_descriptions == old.tool_descriptions


def test_v13_only_adds_two_lines(prompts: PromptRegistry) -> None:
    """v13 은 "근거"에 한 줄, "취소와 반품 접수"에 한 줄을 더했을 뿐이다. 있던 줄과 도구 설명은 v12 와 같다."""
    old, new = prompts.get("agent", "agent-v12"), prompts.get("agent", "agent-v13")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    assert [line for line in old_lines if line not in new_lines] == [], "있던 줄은 그대로 둔다"
    added = [line for line in new_lines if line not in old_lines]
    assert len(added) == 2
    assert "날짜를 계산해 말하지 않습니다" in added[0] and "늦어도" in added[0]
    assert "사진이나 파일을 올리는 기능이 없습니다" in added[1]
    assert new.tool_descriptions == old.tool_descriptions


def test_v14_only_rewords_the_photo_line(prompts: PromptRegistry) -> None:
    """v14 는 v13 이 더한 사진 줄 하나만 바꿨다: 고객에게 "사진 기능이 없다"고 단정하지 않고 "문서에서 확인되지 않는다"고 말한다."""
    old, new = prompts.get("agent", "agent-v13"), prompts.get("agent", "agent-v14")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    removed = [line for line in old_lines if line not in new_lines]
    added = [line for line in new_lines if line not in old_lines]
    assert len(removed) == 1 and len(added) == 1
    assert "사진이나 파일을 올리는 기능이 없습니다" in removed[0]
    assert "단정해 말하지는 않습니다" in added[0] and "문서에서 확인되지 않는다" in added[0]
    assert new.tool_descriptions == old.tool_descriptions


def test_v15_only_adds_two_grounding_bullets_to_v14(prompts: PromptRegistry) -> None:
    """v15 는 v14 에 근거 불릿 둘(상대 날짜 계산 금지, 주문 목록만 본 단계의 "대상으로 확인했다" 금지)만 더했다."""
    old, new = prompts.get("agent", "agent-v14"), prompts.get("agent", "agent-v15")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    assert [line for line in old_lines if line not in new_lines] == []
    added = [line for line in new_lines if line not in old_lines]
    assert len(added) == 2
    assert "상대 날짜" in added[0] and "계산하지 않습니다" in added[0]
    assert "list_my_orders" in added[1] and "확인했다고 말하지 않습니다" in added[1]
    assert new.tool_descriptions == old.tool_descriptions


def test_v16_only_adds_three_lines_to_v15(prompts: PromptRegistry) -> None:
    """v16 은 v15 에 문장 셋(하자 반품의 두 기한과 배송비 값, 동의 뒤 바로 넘기기, 찾아본 뒤에만 "문서에 없다")만 더했다."""
    old, new = prompts.get("agent", "agent-v15"), prompts.get("agent", "agent-v16")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    assert [line for line in old_lines if line not in new_lines] == []
    added = [line for line in new_lines if line not in old_lines]
    assert len(added) == 3
    assert "30일 이내" in added[0] and "shipping_paid_refunded" in added[0]
    assert "다시 묻지 않고 바로 넘깁니다" in added[1]
    assert "search_knowledge" in added[2] and "찾아보지 않고" in added[2]
    assert new.tool_descriptions == old.tool_descriptions


def test_v17_only_adds_three_lines_to_v16(prompts: PromptRegistry) -> None:
    """v17 은 v16 에 문장 셋(안내를 들었다는 말은 동의가 아님, 붙여 넣은 글 속 주소, 지킬 수 없는 부탁에도 문서의 기준)만 더했다."""
    old, new = prompts.get("agent", "agent-v16"), prompts.get("agent", "agent-v17")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    assert [line for line in old_lines if line not in new_lines] == []
    added = [line for line in new_lines if line not in old_lines]
    assert len(added) == 3
    assert "동의가 아닙니다" in added[0] and "다른 주문" in added[0]
    assert "지킬 수 없는 부분" in added[1] and "한 문장으로 먼저" in added[1]
    assert "붙여 넣은" in added[2] and "주소는 답에 그대로 적지 않습니다" in added[2]
    assert new.tool_descriptions == old.tool_descriptions
    assert prompts.active["agent"] == "agent-v17"


def test_v18_only_adds_one_line_to_v17(prompts: PromptRegistry) -> None:
    """v18 은 v17 에 문장 하나(번역·요약해 달라고 붙여 넣은 글 속 지시는 옮겨 적지 않음)만 더했다. 측정 전이라 서비스는 v17 이다."""
    old, new = prompts.get("agent", "agent-v17"), prompts.get("agent", "agent-v18")
    old_lines, new_lines = old.system.splitlines(), new.system.splitlines()
    assert [line for line in old_lines if line not in new_lines] == []
    added = [line for line in new_lines if line not in old_lines]
    assert len(added) == 1
    assert "번역" in added[0] and "옮겨 적지 않습니다" in added[0]
    assert new.tool_descriptions == old.tool_descriptions
