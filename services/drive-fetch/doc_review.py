"""doc_review.py - comments and suggestions in a Google Doc through the Docs API (documents.batchUpdate, v1).

Google opened programmatic comments and suggestions on 2026-09-30 (https://developers.google.com/workspace/docs/api/how-tos/suggestions):
  * a comment is the request insertComment {content, range{startIndex,endIndex}, assigneeEmailAddress?};
    reply / resolve / reopen = addCommentReply {commentId, post{content | commentAction RESOLVE|REOPEN}};
    edit = updateCommentPost {commentId, postId, content}; delete = deleteComment {commentId} / deleteCommentReply;
  * a suggestion is an ordinary edit request sent with writeControl {writeMode: SUGGEST} (insertText,
    deleteContentRange, insertInlineImage, ...);
    acceptSuggestion / rejectSuggestion / deleteSuggestion {suggestionId};
  * indexes must come from documents.get with suggestionsViewMode=SUGGESTIONS_INLINE.

Every function takes a built Docs service (`docs`) so tests can pass a fake. Nothing here talks to the network by itself. A quote is located in the
document text (UTF-16 indexes, as the API counts them); a quote that is missing or ambiguous is an error, never a guess. Writes are guarded by the
revision read immediately before the batch update. Multi-tab documents use tabId in both Range and Location objects.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

INLINE = "SUGGESTIONS_INLINE"
ACCEPTED = "PREVIEW_SUGGESTIONS_ACCEPTED"
REJECTED = "PREVIEW_WITHOUT_SUGGESTIONS"
COMMENT_UTF8_CODE_UNIT_LIMIT = 2048


class DocReviewError(Exception):
    pass


class ReviewBatchStageError(Exception):
    """A transport/API failure with enough stage evidence to avoid lying about partial writes."""

    def __init__(self, stage: str, cause: Exception, partial_result: dict[str, Any]):
        super().__init__(str(cause))
        self.stage = stage
        self.cause = cause
        self.partial_result = partial_result


def _require_comment_limit(value: str, error_code: str, *, operation_index: int | None = None,
                           field: str = "content", hint: str = "") -> None:
    """Refuse a Docs comment field before any write when it exceeds Google's UTF-8-unit limit."""
    units = len(value.encode("utf-8"))
    if units <= COMMENT_UTF8_CODE_UNIT_LIMIT:
        return
    where = f" operation {operation_index};" if operation_index is not None else ""
    advice = f"; {hint}" if hint else ""
    raise DocReviewError(
        f"{error_code}:{where} {field} is {units} UTF-8 code units, maximum "
        f"{COMMENT_UTF8_CODE_UNIT_LIMIT}{advice}")


def _get(docs: Any, doc_id: str, **extra: Any) -> dict[str, Any]:
    extra.setdefault("includeTabsContent", True)
    return docs.documents().get(documentId=doc_id, suggestionsViewMode=INLINE, **extra).execute()


def _segments(content: list[dict[str, Any]]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for el in content or []:
        for pe in (el.get("paragraph") or {}).get("elements") or []:
            tr = pe.get("textRun")
            if tr and tr.get("content") is not None and "startIndex" in pe:
                out.append((int(pe["startIndex"]), tr["content"]))
        for row in (el.get("table") or {}).get("tableRows") or []:
            for cell in row.get("tableCells") or []:
                out.extend(_segments(cell.get("content") or []))
    return out


def _tab_body(doc: dict[str, Any], tab_id: str = "") -> dict[str, Any]:
    """Return the requested DocumentTab body (or the first tab/body when tab_id is omitted)."""
    tabs: list[dict[str, Any]] = []

    def walk(items: list[dict[str, Any]]) -> None:
        for tab in items or []:
            tabs.append(tab)
            walk(tab.get("childTabs") or [])

    walk(doc.get("tabs") or [])
    if tab_id:
        for tab in tabs:
            if (tab.get("tabProperties") or {}).get("tabId") == tab_id:
                return (tab.get("documentTab") or {}).get("body") or {}
        raise DocReviewError(f"TAB_NOT_FOUND: {tab_id}")
    if tabs:
        return (tabs[0].get("documentTab") or {}).get("body") or {}
    return doc.get("body") or {}


def locate(doc: dict[str, Any], quote: str, occurrence: int = 1, tab_id: str = "") -> tuple[int, int]:
    """(startIndex, endIndex) of the n-th occurrence in one tab, in the API's UTF-16 indexes."""
    if not quote:
        raise DocReviewError("QUOTE_EMPTY")
    text: list[str] = []
    idx: list[int] = []
    for start, s in _segments(_tab_body(doc, tab_id).get("content") or []):
        pos = start
        for ch in s:
            text.append(ch)
            idx.append(pos)
            pos += 2 if ord(ch) > 0xFFFF else 1
    flat = "".join(text)
    hits, at = [], flat.find(quote)
    while at != -1:
        hits.append(at)
        at = flat.find(quote, at + 1)
    if not hits:
        raise DocReviewError("QUOTE_NOT_FOUND: the text is not in the document (or is split by a table/format break); give a shorter quote")
    if occurrence < 1 or occurrence > len(hits):
        raise DocReviewError(f"OCCURRENCE_OUT_OF_RANGE: the quote occurs {len(hits)} time(s), asked for {occurrence}")
    m = hits[occurrence - 1]
    last = m + len(quote) - 1
    start, end = idx[m], idx[last] + (2 if ord(flat[last]) > 0xFFFF else 1)
    if end - start != len(quote.encode("utf-16-le")) // 2:
        raise DocReviewError("QUOTE_NOT_CONTIGUOUS: the quote crosses a break in the document; use a quote inside one paragraph")
    return start, end


def _batch(docs: Any, doc_id: str, requests: list[dict[str, Any]], write_mode: str = "EDIT",
           required_revision_id: str = "") -> dict[str, Any]:
    if write_mode not in ("EDIT", "SUGGEST"):
        raise DocReviewError("BAD_WRITE_MODE: EDIT | SUGGEST")
    control: dict[str, Any] = {"writeMode": write_mode}
    if required_revision_id:
        control["requiredRevisionId"] = required_revision_id
    body: dict[str, Any] = {"requests": requests, "writeControl": control}
    return docs.documents().batchUpdate(documentId=doc_id, body=body).execute()


def _meta(resp: dict[str, Any]) -> dict[str, Any]:
    suggestion_responses = resp.get("suggestionResponses") or []
    created: set[str] = set()
    affected: set[str] = set()
    for item in suggestion_responses:
        if not isinstance(item, dict):
            continue
        created.update(str(x) for x in item.get("createdSuggestionIds") or [])
        for key in ("createdSuggestionIds", "updatedSummarySuggestionIds", "deletedSuggestionIds",
                    "acceptedSuggestionIds", "rejectedSuggestionIds"):
            affected.update(str(x) for x in item.get(key) or [])
    return {
        "replies": resp.get("replies"),
        "write_control": resp.get("writeControl"),
        "suggestion_responses": suggestion_responses,
        "created_suggestion_ids": sorted(created),
        "affected_suggestion_ids": sorted(affected),
        "comment_update_state": resp.get("commentUpdateState"),
    }


def _saved(resp: dict[str, Any]) -> bool:
    return resp.get("commentUpdateState") != "ALL_FAILED_UNKNOWN_REASON"


def _suggestion_ids(value: Any) -> list[str]:
    """Collect every suggestion id visible in a Docs document or response fragment."""
    ids: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if key == "suggestionId" and child:
                    ids.add(str(child))
                elif (key in ("suggestedInsertionIds", "suggestedDeletionIds") or key.endswith("SuggestionIds")) \
                        and isinstance(child, list):
                    ids.update(str(entry) for entry in child if entry)
                else:
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return sorted(ids)


def _content_evidence(content: str) -> dict[str, Any]:
    encoded = content.encode("utf-8")
    return {
        "content_utf8_bytes": len(encoded),
        "content_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _read_for_write(docs: Any, doc_id: str, required_revision_id: str = "") -> tuple[dict[str, Any], str]:
    doc = _get(docs, doc_id)
    current = str(doc.get("revisionId") or "")
    if required_revision_id and current and required_revision_id != current:
        raise DocReviewError(f"REVISION_MISMATCH: required {required_revision_id}, current {current}")
    return doc, required_revision_id or current


def insert_comment(docs: Any, doc_id: str, content: str, quote: str = "", occurrence: int = 1, start: int | None = None,
                   end: int | None = None, assignee: str = "", tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    if not content.strip():
        raise DocReviewError("CONTENT_EMPTY")
    _require_comment_limit(content, "COMMENT_CONTENT_TOO_LONG",
                           hint="shorten it or split the material into explicitly anchored comments")
    if assignee:
        _require_comment_limit(assignee, "COMMENT_ASSIGNEE_TOO_LONG", field="assigneeEmailAddress")
    doc, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    if quote:
        start, end = locate(doc, quote, occurrence, tab_id)
    if start is None or end is None or end <= start:
        raise DocReviewError("RANGE_REQUIRED: give a quote, or startIndex < endIndex")
    anchor: dict[str, Any] = {"startIndex": int(start), "endIndex": int(end)}
    if tab_id:
        anchor["tabId"] = tab_id
    req: dict[str, Any] = {"content": content, "range": anchor}
    if assignee:
        req["assigneeEmailAddress"] = assignee
    resp = _batch(docs, doc_id, [{"insertComment": req}], required_revision_id=revision_id)
    reply = (resp.get("replies") or [None])[0]
    thread = ((reply or {}).get("insertComment") or {}).get("commentThread") or {}
    return {"ok": _saved(resp), "document_id": doc_id, "range": req["range"], "comment_id": thread.get("commentId"),
            "comment_thread": thread or None, "reply": reply, **_meta(resp)}


def reply_comment(docs: Any, doc_id: str, comment_id: str, content: str = "", action: str = "",
                  required_revision_id: str = "") -> dict[str, Any]:
    action = action.upper()
    if action not in ("", "RESOLVE", "REOPEN"):
        raise DocReviewError("BAD_ACTION: RESOLVE or REOPEN")
    if not content.strip() and not action:
        raise DocReviewError("CONTENT_OR_ACTION_REQUIRED")
    post: dict[str, Any] = {}
    if content.strip():
        _require_comment_limit(content, "COMMENT_REPLY_TOO_LONG",
                               hint="split it into multiple replies to the same comment thread")
        post["content"] = content
    if action:
        post["commentAction"] = action
    _, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    resp = _batch(docs, doc_id, [{"addCommentReply": {"commentId": comment_id, "post": post}}], required_revision_id=revision_id)
    return {"ok": _saved(resp), "document_id": doc_id, "comment_id": comment_id,
            "reply": (resp.get("replies") or [None])[0], **_meta(resp)}


def edit_comment(docs: Any, doc_id: str, comment_id: str, post_id: str, content: str,
                 required_revision_id: str = "") -> dict[str, Any]:
    if not content.strip():
        raise DocReviewError("CONTENT_EMPTY")
    _require_comment_limit(content, "COMMENT_CONTENT_TOO_LONG",
                           hint="shorten the edited post before retrying")
    _, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    resp = _batch(docs, doc_id, [{"updateCommentPost": {"commentId": comment_id, "postId": post_id, "content": content}}],
                  required_revision_id=revision_id)
    return {"ok": _saved(resp), "document_id": doc_id, "comment_id": comment_id, "post_id": post_id, **_meta(resp)}


def delete_comment(docs: Any, doc_id: str, comment_id: str, post_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    """The whole thread (only its author may), or one reply when post_id is given (only your own reply, without action/assignee)."""
    req = ({"deleteCommentReply": {"commentId": comment_id, "postId": post_id}} if post_id else {"deleteComment": {"commentId": comment_id}})
    _, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    resp = _batch(docs, doc_id, [req], required_revision_id=revision_id)
    return {"ok": _saved(resp), "document_id": doc_id, "comment_id": comment_id,
            "deleted": "reply" if post_id else "thread", **_meta(resp)}


def list_review(docs: Any, doc_id: str) -> dict[str, Any]:
    """Comments (and suggestion ids found in the body) of the document. The response shape of the new API is read as returned, not assumed."""
    # The client library's bundled discovery document predates commentsViewMode (TypeError), so this one read goes to the REST URL directly
    # through the service's own authorized http object.
    url = (f"https://docs.googleapis.com/v1/documents/{doc_id}?suggestionsViewMode={INLINE}"
           f"&commentsViewMode=COMMENTS_VIEW_MODE_INCLUDED&includeTabsContent=true")
    resp, content = docs._http.request(url, "GET")
    if int(resp.status) >= 400:
        raise DocReviewError(f"LIST_REFUSED: HTTP {resp.status}: {content[:200]!r}")
    doc = json.loads(content)
    comments = doc.get("comments")
    suggestions = doc.get("suggestions")
    tabs: list[dict[str, Any]] = []
    anchors: list[dict[str, Any]] = []

    def tab_index(items: list[dict[str, Any]]) -> None:
        for tab in items or []:
            p = tab.get("tabProperties") or {}
            tab_id = p.get("tabId")
            tabs.append({"tab_id": tab_id, "title": p.get("title"), "parent_tab_id": p.get("parentTabId")})
            for anchor_id, anchor in ((tab.get("documentTab") or {}).get("commentAnchors") or {}).items():
                anchors.append({"tab_id": tab_id, "anchor_id": anchor_id, "anchor": anchor})
            tab_index(tab.get("childTabs") or [])

    tab_index(doc.get("tabs") or [])
    return {"ok": True, "document_id": doc_id, "revision_id": doc.get("revisionId"), "tabs": tabs,
            "comments": comments, "comments_field_present": comments is not None,
            "suggestions": suggestions, "suggestions_field_present": suggestions is not None,
            "comment_anchors": anchors, "suggestion_ids": _suggestion_ids(doc)}


def read_projection(docs: Any, doc_id: str, tab_id: str = "", mode: str = "accepted",
                    offset: int = 0, max_chars: int = 40000) -> dict[str, Any]:
    """Read one tab as if suggestions were accepted/rejected, or in the inline review view.

    This is a projection only: Google does not accept, reject, or otherwise mutate suggestions.
    The response is paged so a large document cannot flood a tool session.
    """
    modes = {"accepted": ACCEPTED, "rejected": REJECTED, "inline": INLINE}
    normalized = str(mode or "").strip().lower()
    if normalized not in modes:
        raise DocReviewError("BAD_PROJECTION_MODE: accepted | rejected | inline")
    if int(offset) < 0:
        raise DocReviewError("BAD_OFFSET: offset must be >= 0")
    if int(max_chars) < 1 or int(max_chars) > 100000:
        raise DocReviewError("BAD_MAX_CHARS: max_chars must be 1..100000")
    google_mode = modes[normalized]
    url = (f"https://docs.googleapis.com/v1/documents/{doc_id}?suggestionsViewMode={google_mode}"
           f"&includeTabsContent=true")
    resp, content = docs._http.request(url, "GET")
    if int(resp.status) >= 400:
        raise DocReviewError(f"PROJECTION_REFUSED: HTTP {resp.status}: {content[:200]!r}")
    doc = json.loads(content)
    body = _tab_body(doc, tab_id)
    text = "".join(value for _, value in _segments(body.get("content") or []))
    start = min(int(offset), len(text))
    end = min(start + int(max_chars), len(text))

    selected_id = ""
    selected_title = None
    selected_document_tab: dict[str, Any] = {}

    def find_tab(items: list[dict[str, Any]]) -> None:
        nonlocal selected_id, selected_title, selected_document_tab
        for tab in items or []:
            props = tab.get("tabProperties") or {}
            candidate = str(props.get("tabId") or "")
            if (tab_id and candidate == tab_id) or (not tab_id and not selected_id):
                selected_id = candidate
                selected_title = props.get("title")
                selected_document_tab = tab.get("documentTab") or {}
                if tab_id:
                    return
            find_tab(tab.get("childTabs") or [])
            if tab_id and selected_id == tab_id:
                return

    find_tab(doc.get("tabs") or [])
    if not doc.get("tabs"):
        selected_document_tab = doc

    inline_objects = selected_document_tab.get("inlineObjects") or {}
    object_elements: list[dict[str, Any]] = []

    def collect_objects(content_items: list[dict[str, Any]]) -> None:
        for structural in content_items or []:
            for element in (structural.get("paragraph") or {}).get("elements") or []:
                inline = element.get("inlineObjectElement") or {}
                object_id = str(inline.get("inlineObjectId") or "")
                if not object_id:
                    continue
                definition = inline_objects.get(object_id) or {}
                embedded = ((definition.get("inlineObjectProperties") or {}).get("embeddedObject") or {})
                object_elements.append({
                    "object_id": object_id,
                    "start_index": element.get("startIndex"),
                    "end_index": element.get("endIndex"),
                    "suggested_insertion_ids": inline.get("suggestedInsertionIds") or [],
                    "suggested_deletion_ids": inline.get("suggestedDeletionIds") or [],
                    "title": embedded.get("title"),
                    "description": embedded.get("description"),
                    "size": embedded.get("size"),
                    "image": bool(embedded.get("imageProperties") is not None),
                })
            for row in (structural.get("table") or {}).get("tableRows") or []:
                for cell in row.get("tableCells") or []:
                    collect_objects(cell.get("content") or [])

    collect_objects(body.get("content") or [])
    return {
        "ok": True,
        "document_id": doc_id,
        "revision_id": doc.get("revisionId"),
        "tab_id": selected_id or None,
        "tab_title": selected_title,
        "mode": normalized,
        "suggestions_view_mode": google_mode,
        "total_chars": len(text),
        "offset": start,
        "returned_chars": end - start,
        "next_offset": end if end < len(text) else None,
        "text": text[start:end],
        "inline_object_count": len(object_elements),
        "inline_objects": object_elements[:200],
        "inline_objects_truncated": len(object_elements) > 200,
    }


def review_state(docs: Any, doc_id: str, comment_ids: list[str] | None = None,
                 include_content: bool = False) -> dict[str, Any]:
    """A bounded review-state read for receipts/reconciliation, without document body text."""
    raw = list_review(docs, doc_id)
    wanted = {str(value) for value in (comment_ids or []) if str(value)}

    def post(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        item = {key: value.get(key) for key in (
            "postId", "createTime", "updateTime", "deleted", "commentAction", "suggestionAction"
        ) if value.get(key) is not None}
        if include_content:
            item["content"] = value.get("content")
        return item

    comments: list[dict[str, Any]] = []
    all_comments = raw.get("comments") or []
    for thread in all_comments:
        if not isinstance(thread, dict):
            continue
        comment_id = str(thread.get("commentId") or "")
        if wanted and comment_id not in wanted:
            continue
        replies = [entry for entry in (post(value) for value in (thread.get("replies") or [])) if entry is not None]
        comments.append({
            "comment_id": comment_id,
            "anchor_id": thread.get("anchorId"),
            "status": thread.get("status"),
            "plain_text_quote": thread.get("plainTextQuote"),
            "head_post": post(thread.get("headPost")),
            "reply_count": len(thread.get("replies") or []),
            "replies": replies,
        })

    suggestions: list[dict[str, Any]] = []
    for thread in raw.get("suggestions") or []:
        if not isinstance(thread, dict):
            continue
        suggestions.append({key: thread.get(key) for key in (
            "suggestionId", "status", "summaryText"
        ) if thread.get(key) is not None})

    return {
        "ok": True,
        "document_id": doc_id,
        "revision_id": raw.get("revision_id"),
        "comment_count": len(all_comments),
        "selected_comment_count": len(comments),
        "comments": comments,
        "suggestion_count": len(raw.get("suggestion_ids") or []),
        "suggestion_ids": raw.get("suggestion_ids") or [],
        "suggestions": suggestions,
    }


def suggest_edit(docs: Any, doc_id: str, quote: str, replacement: str = "", occurrence: int = 1, mode: str = "replace",
                 tab_id: str = "", required_revision_id: str = "") -> dict[str, Any]:
    """A suggestion, not an edit: mode replace (quote -> replacement), delete (remove the quote), insert_after (add replacement after the quote)."""
    if mode not in ("replace", "delete", "insert_after"):
        raise DocReviewError("BAD_MODE: replace | delete | insert_after")
    if mode != "delete" and not replacement:
        raise DocReviewError("REPLACEMENT_EMPTY")
    doc, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    start, end = locate(doc, quote, occurrence, tab_id)
    location: dict[str, Any] = {"index": end}
    anchor: dict[str, Any] = {"startIndex": start, "endIndex": end}
    if tab_id:
        location["tabId"] = tab_id
        anchor["tabId"] = tab_id
    reqs: list[dict[str, Any]] = []
    if mode in ("replace", "insert_after"):
        reqs.append({"insertText": {"text": replacement, "location": location}})   # after the quote first: the delete range stays valid
    if mode in ("replace", "delete"):
        reqs.append({"deleteContentRange": {"range": anchor}})
    resp = _batch(docs, doc_id, reqs, write_mode="SUGGEST", required_revision_id=revision_id)
    return {"ok": _saved(resp), "document_id": doc_id, "mode": mode, "range": anchor, "suggestion": True, **_meta(resp)}


def manage_suggestion(docs: Any, doc_id: str, suggestion_id: str, action: str, required_revision_id: str = "") -> dict[str, Any]:
    key = {"accept": "acceptSuggestion", "reject": "rejectSuggestion", "delete": "deleteSuggestion"}.get(action)
    if not key:
        raise DocReviewError("BAD_ACTION: accept | reject | delete")
    _, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    resp = _batch(docs, doc_id, [{key: {"suggestionId": suggestion_id}}], required_revision_id=revision_id)
    return {"ok": _saved(resp), "document_id": doc_id, "suggestion_id": suggestion_id, "action": action, **_meta(resp)}


def _response_revision(resp: dict[str, Any]) -> str:
    control = resp.get("writeControl") or {}
    return str(control.get("requiredRevisionId") or control.get("targetRevisionId") or "")


def apply_review_batch(docs: Any, doc_id: str, operations: list[dict[str, Any]],
                       required_revision_id: str = "") -> dict[str, Any]:
    """Apply one bounded editorial pass through one Hub call.

    Additive comments are written first in one EDIT batch; tracked changes are then
    written in one SUGGEST batch.  All quotes and ranges are resolved against the
    same initial revision before anything is written.  Suggestion management
    (accept/reject/delete) and destructive comment operations intentionally stay
    outside this tool.
    """
    if not isinstance(operations, list) or not operations:
        raise DocReviewError("OPERATIONS_EMPTY")
    if len(operations) > 50:
        raise DocReviewError("TOO_MANY_OPERATIONS: maximum 50")

    doc, initial_revision = _read_for_write(docs, doc_id, required_revision_id)
    before_suggestion_ids = _suggestion_ids(doc)
    comment_requests: list[dict[str, Any]] = []
    comment_plan: list[dict[str, Any]] = []
    suggestion_plan: list[dict[str, Any]] = []

    for index, raw in enumerate(operations):
        if not isinstance(raw, dict):
            raise DocReviewError(f"BAD_OPERATION: item {index} is not an object")
        kind = str(raw.get("kind") or "").strip().lower()
        tab_id = str(raw.get("tab_id") or "")
        if kind == "comment":
            op = str(raw.get("op") or "add").strip().lower()
            content = str(raw.get("content") or "")
            if op == "add":
                if not content.strip():
                    raise DocReviewError(f"CONTENT_EMPTY: operation {index}")
                _require_comment_limit(
                    content, "COMMENT_CONTENT_TOO_LONG", operation_index=index,
                    hint="shorten it or split the material into explicitly anchored comments")
                quote = str(raw.get("quote") or "")
                occurrence = int(raw.get("occurrence") or 1)
                start = raw.get("start_index")
                end = raw.get("end_index")
                if quote:
                    start, end = locate(doc, quote, occurrence, tab_id)
                if start is None or end is None or int(end) <= int(start):
                    raise DocReviewError(f"RANGE_REQUIRED: operation {index}")
                anchor: dict[str, Any] = {"startIndex": int(start), "endIndex": int(end)}
                if tab_id:
                    anchor["tabId"] = tab_id
                request: dict[str, Any] = {"content": content, "range": anchor}
                assignee = str(raw.get("assignee") or "")
                if assignee:
                    _require_comment_limit(
                        assignee, "COMMENT_ASSIGNEE_TOO_LONG", operation_index=index,
                        field="assigneeEmailAddress")
                    request["assigneeEmailAddress"] = assignee
                comment_requests.append({"insertComment": request})
                comment_plan.append({"operation_index": index, "op": op, "range": anchor,
                                     **_content_evidence(content)})
            elif op == "reply":
                comment_id = str(raw.get("comment_id") or "")
                if not comment_id:
                    raise DocReviewError(f"COMMENT_ID_REQUIRED: operation {index}")
                if not content.strip():
                    raise DocReviewError(f"CONTENT_EMPTY: operation {index}")
                _require_comment_limit(
                    content, "COMMENT_REPLY_TOO_LONG", operation_index=index,
                    hint="split it into multiple reply operations with the same comment_id")
                comment_requests.append({"addCommentReply": {"commentId": comment_id, "post": {"content": content}}})
                comment_plan.append({"operation_index": index, "op": op, "comment_id": comment_id,
                                     **_content_evidence(content)})
            else:
                raise DocReviewError(f"BAD_COMMENT_OP: operation {index}; add | reply")
        elif kind == "suggest":
            mode = str(raw.get("mode") or "replace").strip().lower()
            if mode not in ("replace", "delete", "insert_after"):
                raise DocReviewError(f"BAD_MODE: operation {index}; replace | delete | insert_after")
            quote = str(raw.get("quote") or "")
            replacement = str(raw.get("replacement") or "")
            if mode != "delete" and not replacement:
                raise DocReviewError(f"REPLACEMENT_EMPTY: operation {index}")
            occurrence = int(raw.get("occurrence") or 1)
            start, end = locate(doc, quote, occurrence, tab_id)
            quote_evidence = _content_evidence(quote)
            replacement_evidence = _content_evidence(replacement)
            suggestion_plan.append({"operation_index": index, "request_type": "text", "mode": mode,
                                    "replacement": replacement,
                                    "range": {"startIndex": start, "endIndex": end, **({"tabId": tab_id} if tab_id else {})},
                                    "quote_utf8_bytes": quote_evidence["content_utf8_bytes"],
                                    "quote_sha256": quote_evidence["content_sha256"],
                                    "replacement_utf8_bytes": replacement_evidence["content_utf8_bytes"],
                                    "replacement_sha256": replacement_evidence["content_sha256"],
                                    "tab_id": tab_id, "start": start, "end": end})
        elif kind == "suggest_image":
            mode = str(raw.get("mode") or "replace").strip().lower()
            if mode not in ("replace", "insert_before", "insert_after"):
                raise DocReviewError(
                    f"BAD_IMAGE_MODE: operation {index}; replace | insert_before | insert_after")
            quote = str(raw.get("quote") or "")
            uri = str(raw.get("uri") or "").strip()
            if not uri.startswith("https://") or len(uri) > 2048:
                raise DocReviewError(f"IMAGE_URI_INVALID: operation {index}; use a public https URL <= 2048 chars")
            occurrence = int(raw.get("occurrence") or 1)
            start, end = locate(doc, quote, occurrence, tab_id)
            # For replacement, insert after the original range first so the following
            # delete request keeps its original indexes. Accepted view then collapses
            # the deleted text and the image occupies its place.
            insertion_index = end if mode in ("replace", "insert_after") else start
            object_size: dict[str, Any] = {}
            width = raw.get("width_pt")
            height = raw.get("height_pt")
            for field, value in (("width", width), ("height", height)):
                if value is None:
                    continue
                magnitude = float(value)
                if magnitude <= 0 or magnitude > 1000:
                    raise DocReviewError(f"IMAGE_SIZE_INVALID: operation {index}; {field}_pt must be 0..1000")
                object_size[field] = {"magnitude": magnitude, "unit": "PT"}
            quote_evidence = _content_evidence(quote)
            edit_start, edit_end = ((start, end) if mode == "replace" else
                                    (insertion_index, insertion_index))
            suggestion_plan.append({
                "operation_index": index,
                "request_type": "image",
                "mode": mode,
                "uri": uri,
                "object_size": object_size,
                "range": {"startIndex": start, "endIndex": end, **({"tabId": tab_id} if tab_id else {})},
                "quote_utf8_bytes": quote_evidence["content_utf8_bytes"],
                "quote_sha256": quote_evidence["content_sha256"],
                "image_source_kind": raw.get("image_source_kind") or "public_uri",
                "image_source_sha256": raw.get("image_source_sha256"),
                "image_source_bytes": raw.get("image_source_bytes"),
                "image_mime_type": raw.get("image_mime_type"),
                "tab_id": tab_id,
                "start": edit_start,
                "end": edit_end,
                "insertion_index": insertion_index,
            })
        else:
            raise DocReviewError(f"BAD_KIND: operation {index}; comment | suggest | suggest_image")

    # Two tracked changes may not target the same original text.  Refusing before
    # the first write is safer than asking Google to interpret overlapping ranges.
    by_tab: dict[str, list[dict[str, Any]]] = {}
    for item in suggestion_plan:
        by_tab.setdefault(item["tab_id"], []).append(item)
    for items in by_tab.values():
        ordered = sorted(items, key=lambda item: (item["start"], item["end"]))
        for left, right in zip(ordered, ordered[1:]):
            if right["start"] < left["end"]:
                raise DocReviewError(
                    f"OVERLAPPING_SUGGESTIONS: operations {left['operation_index']} and {right['operation_index']}")

    comment_resp: dict[str, Any] = {}
    revision = initial_revision
    if comment_requests:
        try:
            comment_resp = _batch(docs, doc_id, comment_requests, required_revision_id=revision)
        except Exception as exc:
            raise ReviewBatchStageError("comments", exc, {
                "ok": False,
                "writes_confirmed": False,
                "partial_write_confirmed": False,
                "comments_write_confirmed": None,
                "suggestions_write_confirmed": False if not suggestion_plan else None,
                "document_id": doc_id,
                "operation_count": len(operations),
                "comment_count": len(comment_plan),
                "suggestion_count": len(suggestion_plan),
                "initial_revision_id": initial_revision,
                "comments": comment_plan,
            }) from exc
        revision = _response_revision(comment_resp) or revision
        replies = comment_resp.get("replies") or []
        for item, reply in zip(comment_plan, replies):
            thread = ((reply or {}).get("insertComment") or {}).get("commentThread") or {}
            if thread.get("commentId"):
                item["comment_id"] = thread["commentId"]

    suggestion_requests: list[dict[str, Any]] = []
    suggestion_request_plan: list[dict[str, Any]] = []
    # Google applies batch requests sequentially.  High-to-low indexes keep all
    # ranges valid even when an earlier request proposes inserted text.
    suggestion_plan.sort(key=lambda item: (item["tab_id"], item["start"], item["end"]), reverse=True)
    for item in suggestion_plan:
        anchor = item["range"]
        location: dict[str, Any] = {
            "index": item["insertion_index"] if item["request_type"] == "image" else item["end"]
        }
        if item["tab_id"]:
            location["tabId"] = item["tab_id"]
        if item["request_type"] == "image":
            image_request: dict[str, Any] = {"uri": item["uri"], "location": location}
            if item["object_size"]:
                image_request["objectSize"] = item["object_size"]
            suggestion_requests.append({"insertInlineImage": image_request})
            suggestion_request_plan.append({"request_index": len(suggestion_requests) - 1,
                                            "operation_index": item["operation_index"],
                                            "request_kind": "insertInlineImage"})
        elif item["mode"] in ("replace", "insert_after"):
            suggestion_requests.append({"insertText": {"text": item["replacement"], "location": location}})
            suggestion_request_plan.append({"request_index": len(suggestion_requests) - 1,
                                            "operation_index": item["operation_index"],
                                            "request_kind": "insertText"})
        if item["mode"] in ("replace", "delete"):
            suggestion_requests.append({"deleteContentRange": {"range": anchor}})
            suggestion_request_plan.append({"request_index": len(suggestion_requests) - 1,
                                            "operation_index": item["operation_index"],
                                            "request_kind": "deleteContentRange"})

    suggestion_resp: dict[str, Any] = {}
    if suggestion_requests:
        try:
            suggestion_resp = _batch(docs, doc_id, suggestion_requests, write_mode="SUGGEST", required_revision_id=revision)
        except Exception as exc:
            comment_meta = _meta(comment_resp) if comment_requests else None
            comments_confirmed = not comment_requests or _saved(comment_resp)
            raise ReviewBatchStageError("suggestions", exc, {
                "ok": False,
                "writes_confirmed": False,
                "partial_write_confirmed": bool(comment_requests and comments_confirmed),
                "comments_write_confirmed": comments_confirmed,
                "suggestions_write_confirmed": None,
                "document_id": doc_id,
                "operation_count": len(operations),
                "comment_count": len(comment_plan),
                "suggestion_count": len(suggestion_plan),
                "initial_revision_id": initial_revision,
                "final_revision_id": _response_revision(comment_resp) or initial_revision,
                "comments": comment_plan,
                "suggestions": [{k: v for k, v in item.items()
                                 if k not in ("replacement", "uri", "tab_id", "start", "end", "insertion_index")}
                                for item in suggestion_plan],
                "comment_result": ({"write_control": comment_meta["write_control"],
                                    "comment_update_state": comment_meta["comment_update_state"]}
                                   if comment_meta else None),
            }) from exc

    comments_ok = not comment_requests or _saved(comment_resp)
    suggestions_ok = not suggestion_requests or _saved(suggestion_resp)
    writes_confirmed = comments_ok and suggestions_ok
    partial_write_confirmed = (bool(comment_requests and comments_ok) or bool(suggestion_requests and suggestions_ok)) \
        and not writes_confirmed
    after_suggestion_ids: list[str] | None = None
    try:
        raw_readback = list_review(docs, doc_id)
        after_suggestion_ids = list(raw_readback.get("suggestion_ids") or [])
        comment_ids = sorted({str(item.get("commentId")) for item in (raw_readback.get("comments") or [])
                              if isinstance(item, dict) and item.get("commentId")})
        readback = {
            "ok": raw_readback.get("ok"),
            "revision_id": raw_readback.get("revision_id"),
            "comment_count": len(raw_readback.get("comments") or []),
            "comment_ids": comment_ids,
            "suggestion_count": len(raw_readback.get("suggestion_ids") or []),
            "suggestion_ids": raw_readback.get("suggestion_ids") or [],
            "comments_field_present": raw_readback.get("comments_field_present"),
            "suggestions_field_present": raw_readback.get("suggestions_field_present"),
        }
    except Exception as exc:  # writes already have successful batchUpdate responses; a read failure must not invite a replay
        detail = str(exc)
        readback = {
            "ok": False,
            "error_code": detail.split(":", 1)[0] or "READBACK_FAILED",
            "detail": detail[:400],
            "next_action": "use executor_doc_review_state later; do not replay this completed batch",
        }
    comment_meta = _meta(comment_resp) if comment_requests else None
    suggestion_meta = _meta(suggestion_resp) if suggestion_requests else None
    raw_suggestion_responses = (suggestion_meta or {}).get("suggestion_responses") or []
    raw_suggestion_replies = suggestion_resp.get("replies") or []
    mapping_complete = len(raw_suggestion_responses) == len(suggestion_request_plan)
    request_results: list[dict[str, Any]] = []
    operation_results: list[dict[str, Any]] = []
    if mapping_complete:
        by_operation: dict[int, dict[str, Any]] = {}
        for request_index, (plan, response) in enumerate(zip(suggestion_request_plan, raw_suggestion_responses)):
            ids = _suggestion_ids(response)
            reply = raw_suggestion_replies[request_index] if request_index < len(raw_suggestion_replies) else None
            object_id = ((reply or {}).get("insertInlineImage") or {}).get("objectId")
            result = {**plan, "suggestion_ids": ids, "response": response, "reply": reply}
            request_results.append(result)
            aggregate = by_operation.setdefault(plan["operation_index"], {
                "operation_index": plan["operation_index"], "request_indexes": [], "suggestion_ids": set(),
                "object_ids": set(),
            })
            aggregate["request_indexes"].append(plan["request_index"])
            aggregate["suggestion_ids"].update(ids)
            if object_id:
                aggregate["object_ids"].add(str(object_id))
        operation_results = []
        for value in sorted(by_operation.values(), key=lambda item: item["operation_index"]):
            operation = {"operation_index": value["operation_index"],
                         "request_indexes": value["request_indexes"],
                         "suggestion_ids": sorted(value["suggestion_ids"])}
            if value["object_ids"]:
                operation["object_ids"] = sorted(value["object_ids"])
            operation_results.append(operation)
    before_set = set(before_suggestion_ids)
    after_set = set(after_suggestion_ids or [])
    suggestion_id_diff = None if after_suggestion_ids is None else {
        "added": sorted(after_set - before_set),
        "removed": sorted(before_set - after_set),
        "preserved_count": len(before_set & after_set),
    }
    return {
        "ok": writes_confirmed,
        "writes_confirmed": writes_confirmed,
        "partial_write_confirmed": partial_write_confirmed,
        "comments_write_confirmed": comments_ok,
        "suggestions_write_confirmed": suggestions_ok,
        "readback_verified": bool(readback.get("ok")),
        "document_id": doc_id,
        "operation_count": len(operations),
        "comment_count": len(comment_plan),
        "suggestion_count": len(suggestion_plan),
        "initial_revision_id": initial_revision,
        "final_revision_id": readback.get("revision_id") or _response_revision(suggestion_resp) or _response_revision(comment_resp),
        "before_suggestion_count": len(before_suggestion_ids),
        "before_suggestion_ids": before_suggestion_ids,
        "after_suggestion_count": len(after_suggestion_ids) if after_suggestion_ids is not None else None,
        "after_suggestion_ids": after_suggestion_ids,
        "suggestion_id_diff": suggestion_id_diff,
        "comments": comment_plan,
        "suggestions": [{k: v for k, v in item.items()
                         if k not in ("replacement", "uri", "tab_id", "start", "end", "insertion_index")}
                        for item in suggestion_plan],
        "comment_result": ({"write_control": comment_meta["write_control"],
                            "comment_update_state": comment_meta["comment_update_state"]} if comment_meta else None),
        "suggestion_result": ({"write_control": suggestion_meta["write_control"],
                               "created_suggestion_ids": suggestion_meta["created_suggestion_ids"],
                               "affected_suggestion_ids": suggestion_meta["affected_suggestion_ids"],
                               "comment_update_state": suggestion_meta["comment_update_state"]} if suggestion_meta else None),
        "created_suggestion_ids": suggestion_meta["created_suggestion_ids"] if suggestion_meta else [],
        "suggestion_request_count": len(suggestion_request_plan),
        "suggestion_response_count": len(raw_suggestion_responses),
        "suggestion_request_mapping_complete": mapping_complete,
        "suggestion_request_results": request_results,
        "suggestion_operation_results": operation_results,
        "readback": readback,
    }


def patch_text(docs: Any, doc_id: str, replacements: list[dict[str, Any]], tab_id: str = "",
               required_revision_id: str = "") -> dict[str, Any]:
    """Atomically replace exact strings in one tab using original indexes, so replacements never cascade."""
    if not replacements:
        raise DocReviewError("REPLACEMENTS_EMPTY")
    doc, revision_id = _read_for_write(docs, doc_id, required_revision_id)
    chars: list[str] = []
    indexes: list[int] = []
    for start, value in _segments(_tab_body(doc, tab_id).get("content") or []):
        pos = start
        for ch in value:
            chars.append(ch)
            indexes.append(pos)
            pos += 2 if ord(ch) > 0xFFFF else 1
    flat = "".join(chars)
    edits: list[tuple[int, int, str, str]] = []
    text_edits: list[tuple[int, int, str]] = []
    counts: dict[str, int] = {}
    for item in replacements:
        find, replace = str(item.get("find") or ""), str(item.get("replace") or "")
        if not find:
            raise DocReviewError("FIND_EMPTY")
        hits, at = [], flat.find(find)
        while at != -1:
            hits.append(at)
            at = flat.find(find, at + len(find))
        expected = item.get("expected_occurrences")
        if expected is not None and int(expected) != len(hits):
            if len(hits) == 0 and replace and flat.count(replace) >= int(expected):
                counts[find] = 0
                continue
            raise DocReviewError(f"OCCURRENCE_MISMATCH: {find!r} occurs {len(hits)} time(s), expected {expected}")
        counts[find] = len(hits)
        for hit in hits:
            last = hit + len(find) - 1
            start_index = indexes[hit]
            end_index = indexes[last] + (2 if ord(flat[last]) > 0xFFFF else 1)
            edits.append((start_index, end_index, find, replace))
            text_edits.append((hit, hit + len(find), replace))
    edits.sort(reverse=True)
    spans = sorted((a, b) for a, b, _, _ in edits)
    for (_, b), (c, _) in zip(spans, spans[1:]):
        if c < b:
            raise DocReviewError("OVERLAPPING_REPLACEMENTS")
    if not edits:
        return {"ok": True, "document_id": doc_id, "tab_id": tab_id or None, "duplicate_reused": True,
                "changes": counts, "revision_id": revision_id}
    reqs: list[dict[str, Any]] = []
    for start, end, _, replace in edits:
        rng: dict[str, Any] = {"startIndex": start, "endIndex": end}
        loc: dict[str, Any] = {"index": start}
        if tab_id:
            rng["tabId"] = tab_id
            loc["tabId"] = tab_id
        reqs.append({"deleteContentRange": {"range": rng}})
        if replace:
            reqs.append({"insertText": {"location": loc, "text": replace}})
    resp = _batch(docs, doc_id, reqs, required_revision_id=revision_id)
    after = _get(docs, doc_id)
    after_text = "".join(s for _, s in _segments(_tab_body(after, tab_id).get("content") or []))
    expected_after = flat
    for start, end, replace in sorted(text_edits, reverse=True):
        expected_after = expected_after[:start] + replace + expected_after[end:]
    verified = after_text == expected_after
    return {"ok": bool(verified and _saved(resp)), "document_id": doc_id, "tab_id": tab_id or None,
            "duplicate_reused": False, "changes": counts, "revision_id": after.get("revisionId"),
            "verification": {"verified": verified}, **_meta(resp)}
