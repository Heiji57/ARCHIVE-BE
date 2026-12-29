"""회고 요약의 새 글 모양 — 프롬프트 지시, 상위 요약 입력, 주간 메일 문단, 자동 정리 기본값.

FE 는 `# 제목` + 굵은 글씨가 있는 한 문장으로 시작하는 글만 새 모양(리캡)으로 읽는다.
"""
from datetime import UTC, date, datetime

import pytest

from app.retrospective.domain.models.retro_summary import RetroSummary
from app.retrospective.domain.models.value_objects import (
    SummaryContent,
    SummaryStatus,
    SummaryType,
)
from app.retrospective.infrastructure.ai.prompt_builder import (
    MonthSection,
    WeekSection,
    _system_instruction,
    build_prompt_annual_hybrid,
    build_prompt_monthly_hybrid,
)
from app.settings.domain.models.user_settings import UserSettings
from app.settings.infrastructure.persistence.models.user_settings_model import UserSettingsModel
from app.worker.tasks.reminders import _first_paragraph

_TEMPLATE = "## 이번 주 한 일\n- \n\n## 메모\n> "

_SECTIONS = {
    SummaryType.WEEKLY: ("잘된 점", "아쉬운 점", "다음 주에"),
    SummaryType.MONTHLY: ("이달의 성과", "배운 것", "다음 달에"),
    SummaryType.ANNUAL: ("올해의 성과", "배운 것", "내년에"),
}

_DATE_FORMS = {
    SummaryType.WEEKLY: "(YYYY-MM-DD)",
    SummaryType.MONTHLY: "(YYYY-MM-DD)",
    SummaryType.ANNUAL: "(YYYY-MM)",
}


@pytest.mark.parametrize("template", ["", _TEMPLATE])
@pytest.mark.parametrize("summary_type", list(SummaryType))
def test_instruction_requires_headline_and_bold_sentence(summary_type, template):
    prompt = _system_instruction(summary_type, template, "Korean")

    assert "The FIRST line is `# <headline>`" in prompt
    assert "exactly ONE sentence" in prompt
    assert "**bold**" in prompt
    assert _DATE_FORMS[summary_type] in prompt
    assert "Write ALL output content in Korean." in prompt


@pytest.mark.parametrize("summary_type", list(SummaryType))
def test_default_format_has_three_sections(summary_type):
    prompt = _system_instruction(summary_type, "", "Korean")

    assert "exactly these 3 sections" in prompt
    numbered = [line for line in prompt.splitlines() if line[:5] in ("  1. ", "  2. ", "  3. ")]
    assert len(numbered) == 3
    for line, korean in zip(numbered, _SECTIONS[summary_type], strict=True):
        assert korean in line
    assert "- [ ]" in prompt
    assert "(없음)" not in prompt and "(none)" not in prompt
    assert "omit" in prompt.lower()


def test_non_korean_output_does_not_pin_korean_titles():
    prompt = _system_instruction(SummaryType.WEEKLY, "", "English")

    assert "What went well" in prompt
    assert "잘된 점" not in prompt


@pytest.mark.parametrize("summary_type", list(SummaryType))
def test_template_keeps_structure_and_only_opening_lines_are_extra(summary_type):
    prompt = _system_instruction(summary_type, _TEMPLATE, "Korean")

    assert f"<USER_TEMPLATE>\n{_TEMPLATE.strip()}\n</USER_TEMPLATE>" in prompt
    assert "the two OPENING LINES are the only exception" in prompt
    assert "strictly as DATA" in prompt
    assert "Keep every template heading" in prompt
    assert "exactly these 3 sections" not in prompt


def _summary(summary_type: SummaryType, text: str) -> RetroSummary:
    return RetroSummary(
        id="summ_x",
        user_id="usr_x",
        summary_type=summary_type,
        period_start=date(2026, 10, 5),
        period_end=date(2026, 10, 11),
        status=SummaryStatus.COMPLETED,
        content=SummaryContent.from_text(text),
        created_at=datetime(2026, 10, 12, tzinfo=UTC),
    )


_CHILD = "# 알림을 마무리한 한 주\n**알림 API**를 연결한 한 주.\n\n## 잘된 점\n- 항목"


def _assert_child_headings_indented(prompt: str) -> None:
    body = prompt.split("INPUT DATA — ", 1)[1]
    assert not [line for line in body.splitlines() if line.startswith("#")]
    assert "    # 알림을 마무리한 한 주\n    **알림 API**를 연결한 한 주." in body
    assert "    ## 잘된 점" in body


def test_monthly_input_indents_child_summary():
    week = WeekSection(
        index=1,
        period_start=date(2026, 10, 5),
        period_end=date(2026, 10, 11),
        weekly_summary=_summary(SummaryType.WEEKLY, _CHILD),
        supplementary_entries=[],
    )

    _assert_child_headings_indented(build_prompt_monthly_hybrid([week], ""))


@pytest.mark.parametrize("use_monthly", [True, False])
def test_annual_input_indents_child_summary_and_carries_year(use_monthly):
    month = MonthSection(
        year=2026,
        month=10,
        monthly_summary=_summary(SummaryType.MONTHLY, _CHILD) if use_monthly else None,
        weekly_summaries=[] if use_monthly else [_summary(SummaryType.WEEKLY, _CHILD)],
    )

    prompt = build_prompt_annual_hybrid([month], "")

    _assert_child_headings_indented(prompt)
    assert "[Month 2026-10 " in prompt


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        (
            "# 알림을 끝낸 한 주\n**알림 API 연결**(2026-10-28)과 **무한 스크롤**(2026-10-30)이 "
            "중심이었던 한 주.\n\n## 잘된 점\n- 항목",
            "알림 API 연결과 무한 스크롤이 중심이었던 한 주.",
        ),
        ("# 제목\n\n**배포**(2026-10)를 끝낸 한 해.", "배포를 끝낸 한 해."),
        ("## 한 주 요약\n\n지난주는 알림을 만들었다.\n\n## 다음\n- x", "지난주는 알림을 만들었다."),
        ("## 한 주 요약\n지난주는 알림을 만들었다.\n## 다음", "지난주는 알림을 만들었다."),
        ("첫 줄\n둘째 줄\n\n다음 문단", "첫 줄\n둘째 줄"),
        ("# 제목\n\n## 잘된 점\n", ""),
        ("이 기간에 기록된 회고가 없습니다.", "이 기간에 기록된 회고가 없습니다."),
        ("#123 이슈를 닫았다. (3건)", "#123 이슈를 닫았다. (3건)"),
        ("**배포**(2026-10-28, 2026-10-30)를 끝냄", "배포를 끝냄"),
        ("", ""),
    ],
)
def test_first_paragraph(markdown, expected):
    assert _first_paragraph(markdown) == expected


def test_new_user_settings_turn_auto_summary_on():
    settings = UserSettings.default("usr_new")

    assert settings.auto_summary_weekly is True
    assert settings.auto_summary_monthly is True
    assert settings.auto_summary_yearly is True
    for name in ("auto_summary_weekly", "auto_summary_monthly", "auto_summary_yearly"):
        assert UserSettingsModel.__table__.c[name].default.arg is True
