import re
from os import getenv
from time import sleep
from typing import Callable, Optional, cast

import pytest
from lsprotocol.types import (
    TEXT_DOCUMENT_COMPLETION,
    TEXT_DOCUMENT_DEFINITION,
    TEXT_DOCUMENT_DID_CHANGE,
    TEXT_DOCUMENT_DID_CLOSE,
    TEXT_DOCUMENT_DID_OPEN,
    TEXT_DOCUMENT_HOVER,
    CompletionContext,
    CompletionList,
    CompletionParams,
    CompletionTriggerKind,
    DefinitionParams,
    DidChangeTextDocumentParams,
    DidCloseTextDocumentParams,
    DidOpenTextDocumentParams,
    Hover,
    HoverParams,
    Location,
    MarkupContent,
    MarkupKind,
    Position,
    Range,
    TextDocumentContentChangeWholeDocument,
    TextDocumentIdentifier,
    TextDocumentItem,
    TextEdit,
    VersionedTextDocumentIdentifier,
)
from pygls.lsp.server import LanguageServer
from rpm_spec_language_server.server import CompletionToken, RpmSpecLanguageServer
from specfile.macros import Macro, MacroLevel

from .conftest import CLIENT_SERVER_T

_SLEEP_TIMEOUT = float(getenv("TEST_SLEEP_TIMEOUT", 0.5))

_HELLO_SPEC = """Name:       hello-world
Version:    1
Release:    1
Summary:    Most simple RPM package
License:    FIXME

%description
This is my first RPM package, which does nothing.

%global script hello-world.sh
%define dest %{_bindir}/%script
%prep
# we have no source, so nothing here

%build
cat > %script <<EOF
#!/usr/bin/bash
echo Hello world from package %{name}-%{version}
EOF

%install
mkdir -p %{buildroot}%{_bindir}
install -m 755 hello-world.sh %{buildroot}%{dest}

%undefined_macro

%files
/usr/bin/hello-world.sh

%changelog
# let's skip this for now
"""


def open_spec_file(client: LanguageServer, path: str, file_contents: str) -> None:
    client.protocol.notify(
        TEXT_DOCUMENT_DID_OPEN,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=f"file://{path}",
                version=0,
                language_id="rpmspec",
                text=file_contents,
            )
        ),
    )


def test_in_memory_spec_sections(client_server: CLIENT_SERVER_T) -> None:
    client, server = client_server
    open_spec_file(client, (path := "/home/me/specs/hello_world.spec"), _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    assert (
        server.spec_files
        and (uri := f"file://{path}") in server.spec_files
        and str(server.spec_files[uri].spec) == _HELLO_SPEC
    )

    client.protocol.notify(
        TEXT_DOCUMENT_DID_CHANGE,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(version=1, uri=uri),
            content_changes=[
                TextDocumentContentChangeWholeDocument(
                    text=(
                        new_content := "\n".join(
                            (lines := _HELLO_SPEC.splitlines())[:7]
                            + [""] * 3
                            + lines[7:]
                        )
                        # trailing newline to mimic the behavior of Specfile.__str__()
                        + "\n"
                    )
                )
            ],
        ),
    )
    sleep(_SLEEP_TIMEOUT)

    assert str(server.spec_files[uri].spec) == new_content

    client.protocol.notify(
        TEXT_DOCUMENT_DID_CLOSE,
        DidCloseTextDocumentParams(text_document=TextDocumentIdentifier(uri=uri)),
    )
    sleep(_SLEEP_TIMEOUT)

    assert uri not in server.spec_files


_RPM_MACROS_FILE = "/usr/lib/rpm/macros"
# dirty, dirty…
# but sadly we don't know exactly where %_bindir is defined in
# /usr/lib/rpm/macros so we have to find out at runtime :-(
with open(_RPM_MACROS_FILE, "r") as macros_file:
    lines = macros_file.readlines()
    bindir_define_line = -1
    bindir_match_length = 0
    for i, line in enumerate(lines):
        if line.startswith("%_bindir"):
            bindir_define_line = i
            bindir_match_length = re.match(r"%_bindir([\t \f]+)(\S+)", line).end()
            break

assert bindir_define_line > 0, f"Could not find %_bindir in {_RPM_MACROS_FILE}"


@pytest.mark.parametrize(
    "cursor_position,expected_ranges,defined_in_uri",
    [
        (
            # position on %{name}
            Position(line=17, character=34),
            [Range(start=Position(0, 0), end=Position(0, 23))],
            None,
        ),
        (
            # position on %{version}
            Position(line=17, character=44),
            [Range(start=Position(1, 0), end=Position(1, 13))],
            None,
        ),
        (
            # position of %dest in %install
            Position(line=22, character=46),
            [Range(start=Position(10, 0), end=Position(10, 12))],
            None,
        ),
        (
            # position of %script in %build
            Position(line=15, character=9),
            [Range(start=Position(9, 0), end=Position(9, 14))],
            None,
        ),
        # %undefined_macro
        (Position(line=24, character=10), None, None),
        (
            # %_bindir in %install
            Position(line=21, character=27),
            [
                Range(
                    start=Position(bindir_define_line, 0),
                    end=Position(bindir_define_line, bindir_match_length),
                )
            ],
            f"file://{_RPM_MACROS_FILE}",
        ),
    ],
)
def test_jump_to_definition(
    client_server: CLIENT_SERVER_T,
    cursor_position: Position,
    expected_ranges: Optional[list[Range]],
    defined_in_uri: Optional[str],
) -> None:
    client, _ = client_server
    open_spec_file(client, (path := "/home/me/specs/hello_world.spec"), _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_DEFINITION,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=(uri := f"file://{path}")),
            position=cursor_position,
        ),
    ).result()

    assert resp == (
        [Location(uri=defined_in_uri or uri, range=r) for r in expected_ranges]
        if expected_ranges
        else None
    )

    # insert two newlines at the beginning of the spec and repeat the
    # gotoDefinition request with the positions two lines below => should get
    # results shifted by exactly two lines
    client.protocol.notify(
        TEXT_DOCUMENT_DID_CHANGE,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(version=1, uri=uri),
            content_changes=[
                TextDocumentContentChangeWholeDocument(text="\n\n" + _HELLO_SPEC)
            ],
        ),
    )
    sleep(_SLEEP_TIMEOUT)

    def two_lines_below(pos: Position) -> Position:
        return Position(line=pos.line + 2, character=pos.character)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_DEFINITION,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=(uri := f"file://{path}")),
            position=two_lines_below(cursor_position),
        ),
    ).result()

    # we edited that file but if the macro comes from a different file, then the
    # destination will not change
    if defined_in_uri:
        assert expected_ranges
        assert resp == [
            Location(uri=defined_in_uri or uri, range=r) for r in expected_ranges
        ]
    else:
        assert resp == (
            [
                Location(
                    uri=uri,
                    range=Range(
                        start=two_lines_below(r.start), end=two_lines_below(r.end)
                    ),
                )
                for r in expected_ranges
            ]
            if expected_ranges
            else None
        )


def _check_only_macros_completed(completion_list: CompletionList) -> None:
    assert not any(not item.label.startswith("%") for item in completion_list.items)


def _check_only_preamble_items(completion_list: CompletionList) -> None:
    assert all(
        item.label[0].isupper() and not item.label.startswith("%")
        for item in completion_list.items
    )


def _keyword_in_completion_list(keyword: str, completion_list: CompletionList) -> bool:
    return any(item.label == keyword for item in completion_list.items)


def _check_everything_completed(completion_list: CompletionList) -> None:
    assert all(
        # tag extracted from spec.md
        item.label[0].isupper()
        # or it's a scriptlet
        or item.label.startswith("%")
        # or it's a tag taken from specfile.constants and has no documentation
        or (item.label[0].islower() and not item.documentation)
        for item in completion_list.items
    ) and _keyword_in_completion_list("BuildRequires", completion_list)


def _create_check_probably_only_macros_checker(is_vscode: bool):
    if is_vscode:

        def _check_probably_only_macros(completion_list: CompletionList) -> None:
            assert all(not item.label.startswith("%") for item in completion_list.items)
            assert not _keyword_in_completion_list("BuildRequires", completion_list)
            assert _keyword_in_completion_list("prep", completion_list)

        return _check_probably_only_macros
    else:

        def _check_only_macros(completion_list: CompletionList) -> None:
            assert all(item.label.startswith("%") for item in completion_list.items)
            assert _keyword_in_completion_list("%prep", completion_list)

        return _check_only_macros


# @pytest.mark.parametrize("client_server", ["Code"], indirect=["client_server"])
@pytest.mark.parametrize(
    "client_server,position,checker,ctx",
    [
        (None, Position(line=19, character=0), _check_only_macros_completed, None),
        (
            None,
            Position(0, 0),
            _check_only_preamble_items,
            CompletionContext(
                trigger_character="B",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
        (None, Position(0, 0), _check_everything_completed, None),
        (
            "Code",
            Position(0, 0),
            _create_check_probably_only_macros_checker(True),
            CompletionContext(
                trigger_character="%",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
        (
            "emacs",
            Position(0, 0),
            _create_check_probably_only_macros_checker(False),
            CompletionContext(
                trigger_character="%",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
    ],
    indirect=["client_server"],
)
def test_autocomplete(
    client_server: CLIENT_SERVER_T,
    position: Position,
    checker: Callable[[CompletionList], None],
    ctx: Optional[CompletionContext],
) -> None:
    client, _ = client_server
    open_spec_file(client, (path := "/home/me/specs/hello_world.spec"), _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_COMPLETION,
        CompletionParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=position,
            context=ctx,
        ),
    ).result()

    assert isinstance(resp, CompletionList)
    # completions triggered by a tag's first letter are filtered by it
    assert resp.is_incomplete == (
        ctx is not None and ctx.trigger_character not in (None, "%")
    )

    checker(resp)


@pytest.mark.parametrize(
    "client_server,position,ctx,expected_range,expected_items,is_incomplete",
    [
        # %pr| in %prep => everything starting with %pr, replacing %pr
        (
            None,
            Position(line=11, character=3),
            None,
            Range(start=Position(11, 0), end=Position(11, 3)),
            {"%prep": ("%prep", "%prep")},
            True,
        ),
        # %{_bin|dir} in %install => the braces are kept
        (
            None,
            Position(line=21, character=27),
            None,
            Range(start=Position(21, 21), end=Position(21, 27)),
            {"%_bindir": ("%{_bindir", "%{_bindir")},
            True,
        ),
        # Na| in the preamble => tags are matched ignoring case and macros
        # get their % inserted
        (
            None,
            Position(line=0, character=2),
            None,
            Range(start=Position(0, 0), end=Position(0, 2)),
            {"Name": ("Name", "Name")},
            True,
        ),
        # vscode gets labels without % but the % is still replaced
        (
            "Code",
            Position(line=11, character=1),
            CompletionContext(
                trigger_character="%",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
            Range(start=Position(11, 0), end=Position(11, 1)),
            {"prep": ("%prep", "%prep")},
            True,
        ),
    ],
    indirect=["client_server"],
)
def test_autocomplete_text_edit(
    client_server: CLIENT_SERVER_T,
    position: Position,
    ctx: Optional[CompletionContext],
    expected_range: Range,
    expected_items: dict[str, tuple[str, str]],
    is_incomplete: bool,
) -> None:
    client, _ = client_server
    open_spec_file(client, (path := "/home/me/specs/hello_world.spec"), _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_COMPLETION,
        CompletionParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=position,
            context=ctx,
        ),
    ).result()

    assert isinstance(resp, CompletionList)
    assert resp.is_incomplete == is_incomplete
    assert resp.items

    line = _HELLO_SPEC.splitlines()[position.line]
    typed = line[expected_range.start.character : expected_range.end.character]
    for item in resp.items:
        assert isinstance(item.text_edit, TextEdit)
        assert item.text_edit.range == expected_range
        # clients filter the text in the edit's range against the filter text
        assert item.filter_text is not None
        assert item.filter_text.casefold().startswith(typed.casefold())

    items = {item.label: item for item in resp.items}
    for label, (new_text, filter_text) in expected_items.items():
        assert label in items
        assert isinstance((text_edit := items[label].text_edit), TextEdit)
        assert text_edit.new_text == new_text
        assert items[label].filter_text == filter_text


#: _HELLO_SPEC with lines containing escaped percent signs in %build
_ESCAPED_PERCENT_LINES = [
    "echo %%pre",
    "echo %%{_bin",
    "echo 100%%",
    "echo %%%pre",
    "echo %%%?_bin",
]
_ESCAPED_PERCENT_FIRST_LINE = 19
_ESCAPED_PERCENT_SPEC = "\n".join(
    (lines := _HELLO_SPEC.splitlines())[:_ESCAPED_PERCENT_FIRST_LINE]
    + _ESCAPED_PERCENT_LINES
    + lines[_ESCAPED_PERCENT_FIRST_LINE:]
)


def _complete_end_of_line(
    client: LanguageServer, line: int, ctx: Optional[CompletionContext]
) -> CompletionList:
    open_spec_file(
        client, (path := "/home/me/specs/hello_world.spec"), _ESCAPED_PERCENT_SPEC
    )
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_COMPLETION,
        CompletionParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=Position(
                line=line,
                character=len(_ESCAPED_PERCENT_SPEC.splitlines()[line]),
            ),
            context=ctx,
        ),
    ).result()
    assert isinstance(resp, CompletionList)
    return resp


@pytest.mark.parametrize(
    "client_server,line,ctx",
    [
        # %%pre, %%{_bin => literal text, nothing to complete
        (None, _ESCAPED_PERCENT_FIRST_LINE, None),
        (None, _ESCAPED_PERCENT_FIRST_LINE + 1, None),
        # 100%% where the second % triggered the completion
        (
            None,
            _ESCAPED_PERCENT_FIRST_LINE + 2,
            CompletionContext(
                trigger_character="%",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
        (
            "Code",
            _ESCAPED_PERCENT_FIRST_LINE + 2,
            CompletionContext(
                trigger_character="%",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
    ],
    indirect=["client_server"],
)
def test_autocomplete_after_escaped_percent(
    client_server: CLIENT_SERVER_T, line: int, ctx: Optional[CompletionContext]
) -> None:
    client, _ = client_server
    resp = _complete_end_of_line(client, line, ctx)
    assert not resp.is_incomplete
    assert not resp.items


@pytest.mark.parametrize(
    "client_server,line,expected_label,expected_new_text",
    [
        # %%%pre => a literal % followed by the macro %pre
        (None, _ESCAPED_PERCENT_FIRST_LINE + 3, "%prep", "%prep"),
        # %%%?_bin => a literal % followed by %?_bin
        (None, _ESCAPED_PERCENT_FIRST_LINE + 4, "%_bindir", "%?_bindir"),
    ],
    indirect=["client_server"],
)
def test_autocomplete_macro_after_escaped_percent(
    client_server: CLIENT_SERVER_T,
    line: int,
    expected_label: str,
    expected_new_text: str,
) -> None:
    client, _ = client_server
    resp = _complete_end_of_line(client, line, None)

    text = _ESCAPED_PERCENT_SPEC.splitlines()[line]
    # only the last % starts the macro, the escaped %% stays untouched
    expected_range = Range(
        start=Position(line, text.index("%%%") + 2),
        end=Position(line, len(text)),
    )
    assert resp.items
    for item in resp.items:
        assert isinstance(item.text_edit, TextEdit)
        assert item.text_edit.range == expected_range

    items = {item.label: item for item in resp.items}
    assert expected_label in items
    assert isinstance((text_edit := items[expected_label].text_edit), TextEdit)
    assert text_edit.new_text == expected_new_text


@pytest.mark.parametrize("client_server", [None, "Code"], indirect=True)
@pytest.mark.parametrize("section_line", [1, _ESCAPED_PERCENT_FIRST_LINE])
@pytest.mark.parametrize(
    "text,typed,prefix",
    [("%B", "%B", "%"), ("%{B}", "%{B", "%{"), ("%{?B}", "%{?B", "%{?")],
)
def test_autocomplete_macro_triggered_by_tag_letter(
    client_server: CLIENT_SERVER_T,
    section_line: int,
    text: str,
    typed: str,
    prefix: str,
) -> None:
    """The first letters of tags are trigger characters, but after a % only
    macros must be offered and the % must not be dropped.

    """
    client, _server = client_server
    server = cast(RpmSpecLanguageServer, _server)
    server.macros.extend(
        Macro(name, "", "", MacroLevel.GLOBAL, True) for name in ("Bar_x", "bar_x")
    )
    # valid both in the preamble and in %build, even if the macro is empty
    leading = "URL: x"
    spec_lines = _HELLO_SPEC.splitlines()
    spec_lines.insert(section_line, leading + text)
    open_spec_file(
        client, (path := "/home/me/specs/hello_world.spec"), "\n".join(spec_lines)
    )
    sleep(_SLEEP_TIMEOUT)

    end = len(leading + typed)
    resp = client.protocol.send_request(
        TEXT_DOCUMENT_COMPLETION,
        CompletionParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=Position(line=section_line, character=end),
            context=CompletionContext(
                trigger_character="B",
                trigger_kind=CompletionTriggerKind.TriggerCharacter,
            ),
        ),
    ).result()

    assert isinstance(resp, CompletionList)
    assert resp.is_incomplete

    new_texts = set()
    for item in resp.items:
        assert isinstance(item.text_edit, TextEdit)
        assert item.text_edit.range == Range(
            start=Position(section_line, len(leading)),
            end=Position(section_line, end),
        )
        assert item.text_edit.new_text.startswith(prefix)
        new_texts.add(item.text_edit.new_text)

    assert f"{prefix}Bar_x" in new_texts
    # macro names are case-sensitive
    assert all(text.startswith(f"{prefix}B") for text in new_texts)
    assert not {item.label for item in resp.items} & set(server.auto_complete_data.tags)


def _complete_line_in_build(
    client: LanguageServer, line: str, character: int
) -> CompletionList:
    """Request completions in ``line`` inserted into %build"""
    line_no = _ESCAPED_PERCENT_FIRST_LINE
    spec_lines = _HELLO_SPEC.splitlines()
    open_spec_file(
        client, (path := "/home/me/specs/hello_world.spec"), "\n".join(spec_lines)
    )
    # the line under test can be an unfinished macro, which rpm cannot parse:
    # like in an editor, it only appears after the valid spec has been opened
    spec_lines.insert(line_no, line)
    client.protocol.notify(
        TEXT_DOCUMENT_DID_CHANGE,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(
                version=1, uri=f"file://{path}"
            ),
            content_changes=[
                TextDocumentContentChangeWholeDocument(text="\n".join(spec_lines))
            ],
        ),
    )
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_COMPLETION,
        CompletionParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=Position(line=line_no, character=character),
        ),
    ).result()
    assert isinstance(resp, CompletionList)
    return resp


@pytest.mark.parametrize(
    "prefix,sections_offered",
    [("%", True), ("%?", False), ("%!?", False), ("%{", False), ("%{?", False)],
)
def test_autocomplete_sections_only_after_plain_percent(
    client_server: CLIENT_SERVER_T, prefix: str, sections_offered: bool
) -> None:
    client, _ = client_server
    resp = _complete_line_in_build(client, f"echo {prefix}", len(f"echo {prefix}"))

    labels = {item.label for item in resp.items}
    assert "%_bindir" in labels
    for name in ("%build", "%prep", "%if", "%endif"):
        assert (name in labels) == sections_offered


def test_autocomplete_macros_case_sensitive(client_server: CLIENT_SERVER_T) -> None:
    client, _ = client_server
    assert _complete_line_in_build(client, "%_bin", 5).items

    resp = _complete_line_in_build(client, "%_BIN", 5)
    assert not resp.items
    # the client has to ask again once the user corrects the case
    assert resp.is_incomplete


@pytest.mark.parametrize(
    "before,after,new_text",
    [
        # unclosed => closed by the completion
        ("%{_bin", "", "%{_bindir}"),
        ("%{?_bin", "/foo", "%{?_bindir}"),
        ("%{_bin", "/%{name}", "%{_bindir}"),
        # already closed, e.g. by the editor
        ("%{_bin", "}", "%{_bindir"),
        ("%{?_bin", ":%{name}}", "%{?_bindir"),
        # inside of a name, a brace would split it
        ("%{_bin", "dir", "%{_bindir"),
        # nothing to close
        ("%_bin", "", "%_bindir"),
        ("%?_bin", "", "%?_bindir"),
    ],
)
def test_autocomplete_closes_brace(
    client_server: CLIENT_SERVER_T, before: str, after: str, new_text: str
) -> None:
    client, _ = client_server
    resp = _complete_line_in_build(client, before + after, len(before))

    items = {item.label: item for item in resp.items}
    assert isinstance((text_edit := items["%_bindir"].text_edit), TextEdit)
    assert text_edit.new_text == new_text


@pytest.mark.parametrize(
    "path,position",
    [
        # not open in the client and not readable from disk
        ("/nonexistent/not_open.spec", Position(line=0, character=2)),
        # behind the end of the document
        ("/home/me/specs/hello_world.spec", Position(line=1000, character=2)),
    ],
)
def test_completion_token_document_out_of_sync(
    client_server: CLIENT_SERVER_T, path: str, position: Position
) -> None:
    client, _server = client_server
    server = cast(RpmSpecLanguageServer, _server)
    open_spec_file(client, "/home/me/specs/hello_world.spec", _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    assert server.completion_token_at(
        TextDocumentIdentifier(uri=f"file://{path}"), position
    ) == CompletionToken(prefix="", word="", range=Range(start=position, end=position))


@pytest.mark.parametrize(
    "client_server, is_vscode",
    [("Code", True), ("emacs", False)],
    indirect=["client_server"],
)
def test_vscode_detection(client_server: CLIENT_SERVER_T, is_vscode: bool) -> None:
    _, server = client_server
    assert cast(RpmSpecLanguageServer, server).is_vscode_connected == is_vscode


@pytest.mark.parametrize(
    "position, expected_hover",
    [  # position on %{name}
        (Position(line=17, character=34), "hello-world"),
        # position on %{version}
        (Position(line=17, character=44), "1"),
        # position of %dest in %install
        (Position(line=22, character=46), "/usr/bin/hello-world.sh"),
        # position of %script in %build
        (Position(line=15, character=9), "hello-world.sh"),
        # %undefined_macro
        (Position(line=24, character=10), None),
        # %_bindir in %install
        (Position(line=21, character=27), "/usr/bin"),
    ],
)
def test_hover(
    client_server: CLIENT_SERVER_T, position: Position, expected_hover: Optional[str]
) -> None:
    client, _ = client_server
    open_spec_file(client, (path := "/home/me/specs/hello_world.spec"), _HELLO_SPEC)
    sleep(_SLEEP_TIMEOUT)

    resp = client.protocol.send_request(
        TEXT_DOCUMENT_HOVER,
        HoverParams(
            text_document=TextDocumentIdentifier(uri=f"file://{path}"),
            position=position,
        ),
    ).result()

    if expected_hover:
        assert (
            Hover(
                contents=MarkupContent(
                    value=f"```bash\n{expected_hover}\n```", kind=MarkupKind.Markdown
                )
            )
            == resp
        )
    else:
        assert resp is None
