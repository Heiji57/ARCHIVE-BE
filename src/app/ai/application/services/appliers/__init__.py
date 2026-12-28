"""제안 종류 → 적용하는 방법. 새 종류는 여기와 `ProposalKind` 에 더한다."""

from app.ai.application.ports import RetroPort, TodoPort, WorkspacePorts
from app.ai.application.services.appliers.base import ProposalApplier
from app.ai.application.services.appliers.organize import (
    FolderMoveApplier,
    TagDeleteApplier,
    TagRenameApplier,
)
from app.ai.application.services.appliers.retro import (
    RetroDeleteApplier,
    RetroDraftApplier,
    RetroEditApplier,
    RetroPushApplier,
)
from app.ai.application.services.appliers.summary import SummaryGenerateApplier
from app.ai.application.services.appliers.todo import (
    TodoAddApplier,
    TodoDeleteApplier,
    TodoPatchApplier,
)


def build_appliers(
    todos: TodoPort, retros: RetroPort, workspace: WorkspacePorts
) -> dict[str, ProposalApplier]:
    patch = TodoPatchApplier(todos)
    out: dict[str, ProposalApplier] = {
        "add": TodoAddApplier(todos),
        "move": patch,
        "todo_update": patch,
        "todo_delete": TodoDeleteApplier(todos),
        "retro_draft": RetroDraftApplier(retros),
        "retro_edit": RetroEditApplier(retros),
        "retro_delete": RetroDeleteApplier(retros),
    }
    if workspace.tags is not None:
        out["tag_rename"] = TagRenameApplier(workspace.tags)
        out["tag_delete"] = TagDeleteApplier(workspace.tags)
    if workspace.folders is not None:
        out["folder_move"] = FolderMoveApplier(workspace.folders)
    if workspace.summaries is not None:
        out["summary_generate"] = SummaryGenerateApplier(workspace.summaries)
    if workspace.publish is not None:
        out["retro_push"] = RetroPushApplier(retros, workspace.publish)
    return out
