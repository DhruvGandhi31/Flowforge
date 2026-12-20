"""Parse workflow YAML into a validated ``WorkflowSpec``.

The YAML loader is stricter than ``yaml.safe_load``: it rejects duplicate keys (which would let a
later key silently override an earlier one, e.g. a second ``allowed_tasks``), rejects aliases
(no "billion laughs" expansion), and caps the input size. Only plain YAML types are built.
"""

from typing import Any, Final

import yaml
from pydantic import BaseModel, ValidationError

from flowforge_schema.spec import WorkflowSpec

MAX_SPEC_BYTES: Final = 64 * 1024


class SpecIssue(BaseModel):
    loc: str
    msg: str


class SpecValidationError(ValueError):
    def __init__(self, issues: list[SpecIssue]) -> None:
        self.issues = issues
        super().__init__("; ".join(f"{i.loc}: {i.msg}" if i.loc else i.msg for i in issues))


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()  # type: ignore[no-untyped-call]
            raise yaml.constructor.ConstructorError(
                None, None, "YAML aliases are not allowed", event.start_mark
            )
        return super().compose_node(parent, index)


def _construct_mapping(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node)
        try:
            duplicate = key in seen
        except TypeError:
            raise yaml.constructor.ConstructorError(
                None, None, "mapping keys must be plain scalars", key_node.start_mark
            ) from None
        if duplicate:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def load_yaml(text: str) -> Any:  # noqa: ANN401 - YAML can be any plain value
    if len(text.encode("utf-8")) > MAX_SPEC_BYTES:
        raise SpecValidationError([SpecIssue(loc="", msg=f"spec exceeds {MAX_SPEC_BYTES} bytes")])
    try:
        return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - _StrictLoader extends SafeLoader
    except yaml.MarkedYAMLError as exc:
        where = f" (line {exc.problem_mark.line + 1})" if exc.problem_mark else ""
        raise SpecValidationError([SpecIssue(loc="", msg=f"{exc.problem}{where}")]) from None
    except yaml.YAMLError:
        raise SpecValidationError([SpecIssue(loc="", msg="invalid YAML")]) from None


def parse_spec(text: str) -> WorkflowSpec:
    """Parse and validate a workflow spec. Raises ``SpecValidationError`` with every issue found."""
    data = load_yaml(text)
    if not isinstance(data, dict):
        raise SpecValidationError([SpecIssue(loc="", msg="spec must be a YAML mapping")])
    try:
        return WorkflowSpec.model_validate(data)
    except ValidationError as exc:
        raise SpecValidationError(_issues_from(exc)) from None


def _issues_from(exc: ValidationError) -> list[SpecIssue]:
    issues: list[SpecIssue] = []
    for err in exc.errors(include_url=False, include_input=False):
        if err["type"] == "workflow_semantics":
            problems = err.get("ctx", {}).get("problems", [])
            issues += [SpecIssue(loc=loc, msg=msg) for loc, msg in problems]
        else:
            loc = ".".join(str(part) for part in err["loc"])
            issues.append(SpecIssue(loc=loc, msg=err["msg"]))
    return issues
