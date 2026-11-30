"""Turn a `uiautomator dump` into a compact list of elements Claude can act on."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_SPACE = re.compile(r"\s+")

Box = tuple[int, int, int, int]


@dataclass
class Element:
    index: int
    kind: str  # "control" (something you can act on) or "text" (static text)
    cls: str
    text: str
    desc: str
    rid: str
    package: str
    bounds: Box
    clickable: bool = False
    long_clickable: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    editable: bool = False
    focused: bool = False
    selected: bool = False
    enabled: bool = True
    password: bool = False
    hint: str = ""
    detail: str = ""  # text found inside a control, e.g. the labels inside a list row

    @property
    def label(self) -> str:
        return self.text or self.desc or self.detail or self.hint

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return (left + right) // 2, (top + bottom) // 2

    @property
    def actionable(self) -> bool:
        return self.kind == "control"


def _clean(value: str | None) -> str:
    return _SPACE.sub(" ", value or "").strip()


def _bool(attrs: dict[str, str], name: str) -> bool:
    return attrs.get(name) == "true"


def _bounds(attrs: dict[str, str]) -> Box | None:
    m = _BOUNDS.match(attrs.get("bounds", ""))
    if not m:
        return None
    return tuple(int(v) for v in m.groups())  # type: ignore[return-value]


def _clip(box: Box, screen: tuple[int, int] | None) -> Box | None:
    left, top, right, bottom = box
    if screen:
        width, height = screen
        left, top = max(0, left), max(0, top)
        right, bottom = min(width, right), min(height, bottom)
    if right - left < 2 or bottom - top < 2:
        return None
    return left, top, right, bottom


def screen_size_from_xml(xml_text: str) -> tuple[int, int] | None:
    """The largest top-level node is the full display in its current rotation."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None
    best: tuple[int, int] | None = None
    for node in root:
        box = _bounds(node.attrib)
        if box and box[0] == 0 and box[1] == 0:
            size = (box[2], box[3])
            if best is None or size[0] * size[1] > best[0] * best[1]:
                best = size
    return best


def _short_class(cls: str) -> str:
    return cls.rsplit(".", 1)[-1] if cls else "View"


def _short_id(rid: str) -> str:
    return rid.split(":id/", 1)[-1] if rid else ""


def _is_control(attrs: dict[str, str]) -> bool:
    cls = attrs.get("class", "")
    return (
        _bool(attrs, "clickable")
        or _bool(attrs, "long-clickable")
        or _bool(attrs, "scrollable")
        or _bool(attrs, "checkable")
        or "EditText" in cls
        or "AutoCompleteTextView" in cls
    )


def _descendant_text(node: ET.Element, exclude: set[str]) -> str:
    """Text inside a control that belongs to it, not to controls nested inside it. A list
    container would otherwise wear every row's text as its own label."""
    seen: list[str] = []
    stack = list(node)[::-1]
    while stack:
        child = stack.pop()
        if _is_control(child.attrib):
            continue  # a nested control is listed separately and keeps its text to itself
        for value in (_clean(child.attrib.get("text")), _clean(child.attrib.get("content-desc"))):
            if value and value not in exclude and value not in seen:
                seen.append(value)
        stack.extend(list(child)[::-1])
    joined = " · ".join(seen)
    return joined if len(joined) <= 100 else joined[:99] + "…"


def parse_ui(xml_text: str, screen: tuple[int, int] | None = None) -> list[Element]:
    """Controls (clickable, editable, scrollable, checkable) plus loose text, in screen order."""
    root = ET.fromstring(xml_text)
    if screen is None:
        screen = screen_size_from_xml(xml_text)
    out: list[Element] = []

    def visit(node: ET.Element, inside_control: bool, context: str) -> None:
        attrs = node.attrib
        child_inside, child_context = inside_control, context
        if node.tag == "node":
            box = _bounds(attrs)
            box = _clip(box, screen) if box else None
            cls = attrs.get("class", "")
            text = _clean(attrs.get("text"))
            desc = _clean(attrs.get("content-desc"))
            editable = "EditText" in cls or "AutoCompleteTextView" in cls
            is_control = _is_control(attrs)
            if box and is_control:
                element = Element(
                    index=len(out) + 1,
                    kind="control",
                    cls=_short_class(cls),
                    text=text,
                    desc=desc,
                    rid=_short_id(attrs.get("resource-id", "")),
                    package=attrs.get("package", ""),
                    bounds=box,
                    clickable=_bool(attrs, "clickable"),
                    long_clickable=_bool(attrs, "long-clickable"),
                    scrollable=_bool(attrs, "scrollable"),
                    checkable=_bool(attrs, "checkable"),
                    checked=_bool(attrs, "checked"),
                    editable=editable,
                    focused=_bool(attrs, "focused"),
                    selected=_bool(attrs, "selected"),
                    enabled=attrs.get("enabled", "true") == "true",
                    password=_bool(attrs, "password"),
                    hint=_clean(attrs.get("hint")),
                )
                if not element.scrollable:
                    element.detail = _descendant_text(node, {text, desc})
                if not element.label and context:
                    element.detail = f"in: {context}"  # e.g. the switch inside an "Airplane mode" row
                out.append(element)
                child_inside = True
                if not element.scrollable and element.label:
                    child_context = element.label[:60]
            elif box and (text or desc) and not inside_control:
                out.append(
                    Element(
                        index=len(out) + 1,
                        kind="text",
                        cls=_short_class(cls),
                        text=text,
                        desc=desc,
                        rid=_short_id(attrs.get("resource-id", "")),
                        package=attrs.get("package", ""),
                        bounds=box,
                        enabled=attrs.get("enabled", "true") == "true",
                        selected=_bool(attrs, "selected"),
                    )
                )
        for child in node:
            visit(child, child_inside, child_context)

    visit(root, False, "")
    return out


def find_elements(elements: list[Element], query: str, exact: bool = False) -> list[Element]:
    """Elements whose text, description, id or inner text match `query`, best matches first."""
    q = query.casefold().strip()
    if not q:
        return []

    def score(e: Element) -> int | None:
        primary = [e.text.casefold(), e.desc.casefold(), e.hint.casefold()]
        if q in primary:
            return 0
        if q == e.rid.casefold():
            return 1
        if exact:
            return None
        if any(q in field for field in primary):
            return 2
        if q in e.detail.casefold():
            return 3
        if q in e.rid.casefold():
            return 4
        return None

    scored = [(s, e) for e in elements if (s := score(e)) is not None]
    scored.sort(key=lambda pair: (pair[0], 0 if pair[1].actionable else 1, len(pair[1].label)))
    return [e for _, e in scored]


def format_element(e: Element, to_shot) -> str:
    """One line per element. `to_shot` maps device pixels to screenshot pixels."""
    cx, cy = to_shot(*e.center)
    parts = [f"[{e.index}]", e.cls]
    if e.text:
        parts.append(json.dumps(e.text[:100], ensure_ascii=False))
    if e.desc and e.desc != e.text:
        parts.append("desc=" + json.dumps(e.desc[:100], ensure_ascii=False))
    if e.hint and not e.text:
        parts.append("hint=" + json.dumps(e.hint[:60], ensure_ascii=False))
    if e.detail:
        parts.append("{" + e.detail + "}")
    if e.rid:
        parts.append(f"id={e.rid}")
    flags = []
    if e.actionable:
        if e.editable:
            flags.append("input")
        if e.clickable:
            flags.append("tap")
        if e.long_clickable:
            flags.append("long-press")
        if e.scrollable:
            flags.append("scroll")
        if e.checkable:
            flags.append("on" if e.checked else "off")
    if e.focused:
        flags.append("focused")
    if e.selected:
        flags.append("selected")
    if e.password:
        flags.append("password")
    if not e.enabled:
        flags.append("disabled")
    if flags:
        parts.append("[" + ",".join(flags) + "]")
    parts.append(f"@({cx},{cy})")
    if e.scrollable:
        left, top = to_shot(e.bounds[0], e.bounds[1])
        right, bottom = to_shot(e.bounds[2], e.bounds[3])
        parts.append(f"area=({left},{top})-({right},{bottom})")
    return " ".join(parts)
