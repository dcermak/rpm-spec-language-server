import os.path
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import metadata
from typing import Optional, Union, overload
from urllib.parse import unquote, urlparse

import rpm
from lsprotocol.types import (
    INITIALIZE,
    TEXT_DOCUMENT_COMPLETION,
    TEXT_DOCUMENT_DEFINITION,
    TEXT_DOCUMENT_DID_CHANGE,
    TEXT_DOCUMENT_DID_CLOSE,
    TEXT_DOCUMENT_DID_OPEN,
    TEXT_DOCUMENT_DID_SAVE,
    TEXT_DOCUMENT_DOCUMENT_SYMBOL,
    TEXT_DOCUMENT_HOVER,
    ClientInfo,
    CompletionItem,
    CompletionList,
    CompletionOptions,
    CompletionParams,
    DefinitionParams,
    DidChangeTextDocumentParams,
    DidCloseTextDocumentParams,
    DidOpenTextDocumentParams,
    DidSaveTextDocumentParams,
    DocumentSymbol,
    DocumentSymbolParams,
    Hover,
    HoverParams,
    InitializeParams,
    Location,
    LocationLink,
    MarkupContent,
    MarkupKind,
    Position,
    Range,
    SymbolInformation,
    TextDocumentIdentifier,
    TextDocumentItem,
    TextEdit,
)
from pygls.lsp.server import LanguageServer
from specfile.exceptions import RPMException
from specfile.macros import Macro, MacroLevel, Macros
from specfile.specfile import Specfile

from rpm_spec_language_server.document_symbols import SpecSections
from rpm_spec_language_server.extract_docs import (
    create_autocompletion_documentation_from_spec_md,
    retrieve_spec_md,
)
from rpm_spec_language_server.logging import LOGGER
from rpm_spec_language_server.macros import (
    get_macro_string_at_position,
)
from rpm_spec_language_server.util import (
    position_from_match,
    spec_from_text,
)

#: Matches the macro or tag name that is being typed at the end of a line
#: (i.e. the text before the cursor). A macro may be prefixed with ``%``,
#: ``%{``, ``%{?``, ``%{!?``, etc. The whole run of ``%`` in front of the
#: name is captured, as ``%%`` is an escaped (literal) percent sign: only an
#: odd number of them starts a macro.
_COMPLETION_TOKEN_RE = re.compile(
    r"(?P<percents>%*)(?:(?<=%)(?P<brace>\{?[?!]*))?(?P<word>\w*)$"
)

#: A completion candidate: the bare name (macros without the leading ``%``)
#: and its optional documentation
_Candidate = tuple[str, Optional[str]]


@dataclass(frozen=True)
class CompletionToken:
    """The (partial) macro or tag name in front of the cursor which a
    completion request should complete.

    """

    #: the macro prefix (e.g. ``%`` or ``%{?``) or an empty string for a
    #: plain word
    prefix: str

    #: the part of the name that has already been typed
    word: str

    #: range of ``prefix + word`` in the document (in client units), ends at
    #: the cursor
    range: Range

    #: text to append to a completed name: the missing ``}`` of an unclosed
    #: ``%{`` or an empty string
    suffix: str = ""


def _is_brace_unclosed(text_after_cursor: str) -> bool:
    """Check whether a ``%{`` in front of the cursor still needs its ``}``,
    given the rest of the line.

    If the cursor is inside of a name (``%{_bin|dir``), then a brace must not
    be inserted, as it would split the name.

    """
    if re.match(r"\w", text_after_cursor):
        return False

    depth = 0
    for char in text_after_cursor:
        if char == "{":
            depth += 1
        elif char == "}":
            if depth == 0:
                return False
            depth -= 1
    return True


def _filter_by_prefix(
    candidates: Sequence[_Candidate], word: str, case_sensitive: bool = False
) -> tuple[list[_Candidate], bool]:
    """Return the candidates whose name starts with ``word`` (ignoring case
    unless ``case_sensitive`` is set) and whether any candidate has been
    dropped.

    """
    if not word:
        return list(candidates), False

    if case_sensitive:
        matching = [c for c in candidates if c[0].startswith(word)]
    else:
        folded = word.casefold()
        matching = [c for c in candidates if c[0].casefold().startswith(folded)]
    return matching, len(matching) < len(candidates)


class RpmSpecLanguageServer(LanguageServer):
    _CONDITION_KEYWORDS = [
        # from https://github.com/rpm-software-management/rpm/blob/7d3d9041af2d75c4709cf7a721daf5d1787cce14/build/rpmbuild_internal.h#L58
        "%endif",
        "%else",
        "%if",
        "%ifarch",
        "%ifnarch",
        "%ifos",
        "%ifnos",
        "%include",
        "%elifarch",
        "%elifos",
        "%elif",
    ]

    def __init__(self, container_mount_path: Optional[str] = None) -> None:
        super().__init__(
            name := "rpm_spec_language_server",
            metadata.version(name),
        )
        self._client_info: Optional[ClientInfo] = None
        self.spec_files: dict[str, SpecSections] = {}
        self.macros = Macros.dump()
        self.auto_complete_data = create_autocompletion_documentation_from_spec_md(
            retrieve_spec_md() or ""
        )
        self._container_path: str = container_mount_path or ""

    @property
    def is_vscode_connected(self) -> bool:
        """Try to guess from the LSP's client_info whether it is VSCode."""
        if self._client_info:
            return self._client_info.name.lower().startswith("code")
        return False

    def completion_token_at(
        self, text_document: TextDocumentIdentifier, position: Position
    ) -> Optional[CompletionToken]:
        """Find the (partial) macro or tag name directly in front of
        ``position`` in the document. If the document cannot be read, an empty
        token at ``position`` is returned.

        ``None`` is returned if the name follows an escaped ``%%``, i.e. it is
        literal text and there is nothing to complete.

        """
        empty = CompletionToken(
            prefix="", word="", range=Range(start=position, end=position)
        )
        try:
            # If the document is not open in the workspace (e.g. it is only
            # known from a cache or the spec lives in a container), pygls
            # silently falls back to reading the URI's path from disk, which
            # can fail.
            document = self.workspace.get_text_document(text_document.uri)
            lines = document.lines
        except (OSError, UnicodeDecodeError):
            return empty

        if position.line >= len(lines):
            return empty

        codec = document.position_codec
        # pass a copy, position_from_client_units can modify its argument
        cursor = codec.position_from_client_units(
            lines, Position(line=position.line, character=position.character)
        )
        line = lines[cursor.line].rstrip("\r\n")
        match = _COMPLETION_TOKEN_RE.search(line[: cursor.character])
        assert match, "all parts of the regex are optional, it always matches"

        percents = len(match.group("percents"))
        if percents and percents % 2 == 0:
            # %%, %%%%, ... are literal percent signs, not a macro
            return None

        # leading %% pairs are escaped percent signs and not part of the token
        prefix = "%" + (match.group("brace") or "") if percents else ""
        start = cursor.character - len(prefix) - len(match.group("word"))
        return CompletionToken(
            prefix=prefix,
            word=match.group("word"),
            range=codec.range_to_client_units(
                lines,
                Range(
                    start=Position(line=cursor.line, character=start),
                    end=Position(line=cursor.line, character=cursor.character),
                ),
            ),
            suffix=(
                "}"
                if "{" in prefix and _is_brace_unclosed(line[cursor.character :])
                else ""
            ),
        )

    def _macro_candidates(self, only_macros: bool = False) -> list[_Candidate]:
        """Return all macros and, unless ``only_macros`` is set, also the
        sections, scriptlets and conditionals, which start with a ``%`` too.

        """
        candidates: list[_Candidate] = []
        if not only_macros:
            candidates.extend(
                (key[1:], value)
                for key, value in self.auto_complete_data.scriptlets.items()
            )
            candidates.extend(
                (keyword[1:], None) for keyword in self._CONDITION_KEYWORDS
            )
        candidates.extend((macro.name, None) for macro in self.macros)
        return candidates

    def macro_completions(
        self, with_percent: bool, token: CompletionToken
    ) -> tuple[list[CompletionItem], bool]:
        """Create completion items for macros, scriptlets and conditionals.

        Only items starting with the typed part of ``token`` are returned
        (macro names are case-sensitive), each with a ``textEdit`` replacing
        the whole token (including the ``%``). After ``%{``, ``%?``, etc. only
        macros are returned, as sections and conditionals can only follow a
        plain ``%``. The second element of the returned tuple indicates whether
        items have been dropped by this filtering.

        """
        # vscode does weird things with completions and sometimes needs the % to
        # be written in front of macros and sometimes not.
        # Other clients (lsp-mode.el, eglot.el, vim) on the other hand do not
        # like it to have their trigger character removed and discard such
        # completion items. Thus we have to include the % always for these
        # clients
        if not self.is_vscode_connected:
            with_percent = True

        candidates, filtered = _filter_by_prefix(
            self._macro_candidates(only_macros=token.prefix not in ("", "%")),
            token.word,
            case_sensitive=True,
        )

        def make_item(name: str, documentation: Optional[str]) -> CompletionItem:
            label = f"%{name}" if with_percent else name
            # the filter text has to match the text in the edit's range, which
            # may or may not include the % (or %{ etc.)
            if token.prefix:
                filter_text = f"{token.prefix}{name}"
                new_text = f"{filter_text}{token.suffix}"
            else:
                filter_text, new_text = name, f"%{name}"
            return CompletionItem(
                label=label,
                documentation=documentation,
                filter_text=filter_text,
                text_edit=TextEdit(range=token.range, new_text=new_text),
            )

        return [make_item(name, doc) for name, doc in candidates], filtered

    def tag_completions(
        self, token: CompletionToken, trigger_char: Optional[str] = None
    ) -> tuple[list[CompletionItem], bool]:
        """Create completion items for preamble and dependency tags starting
        with the typed part of ``token`` (ignoring case, as rpm does), each
        with a ``textEdit`` replacing ``token``. If nothing has been typed
        (i.e. the document is not in sync), then fall back to tags starting
        with ``trigger_char``. The second element of the returned tuple
        indicates whether items have been dropped by the filtering.

        """
        tags = list(self.auto_complete_data.tags.items())
        if token.word or not trigger_char:
            candidates, filtered = _filter_by_prefix(tags, token.word)
        else:
            candidates, filtered = _filter_by_prefix(
                tags, trigger_char, case_sensitive=True
            )
        return [
            CompletionItem(
                label=tag,
                documentation=doc,
                filter_text=tag,
                text_edit=TextEdit(range=token.range, new_text=tag),
            )
            for tag, doc in candidates
        ], filtered

    @property
    def trigger_characters(self) -> list[str]:
        return list(set(tag[0] for tag in self.auto_complete_data.tags).union({"%"}))

    def spec_sections_from_cache_or_file(
        self, text_document: Union[TextDocumentIdentifier, TextDocumentItem]
    ) -> Optional[SpecSections]:
        if sections := self.spec_files.get((uri := text_document.uri), None):
            return sections

        if not (spec := self.spec_from_text_document(text_document)):
            return None

        self.spec_files[uri] = (sect := SpecSections.parse(spec))
        return sect

    def _spec_path_from_uri(self, uri: str) -> Optional[str]:
        url = urlparse(uri)
        path = unquote(url.path)

        if url.scheme != "file" or not path.endswith(".spec"):
            return None

        if self._container_path:
            return os.path.join(self._container_path, os.path.basename(path))

        return path

    def spec_from_text_document(
        self,
        text_document: Union[TextDocumentIdentifier, TextDocumentItem],
    ) -> Optional[Specfile]:
        """Load a Specfile from a ``TextDocumentIdentifier`` or ``TextDocumentItem``.

        For ``TextDocumentIdentifier``s, load the file from disk and create the
        ``Specfile`` instance. For ``TextDocumentItem``s, load the spec from the
        in-memory representation.

        Returns ``None`` if the spec cannot be parsed.

        """
        path = self._spec_path_from_uri(text_document.uri)

        if not path:
            return None

        if not (text := getattr(text_document, "text", None)):
            try:
                return Specfile(path)
            except RPMException as rpm_exc:
                LOGGER.debug("Failed to parse spec %s, got %s", path, rpm_exc)
                return None

        return spec_from_text(text, os.path.basename(path))

    @overload
    def get_macro_under_cursor(
        self,
        *,
        spec: Specfile,
        position: Position,
        macros_dump: Optional[list[Macro]] = None,
    ) -> Optional[Union[Macro, str]]: ...

    @overload
    def get_macro_under_cursor(
        self,
        *,
        text_document: TextDocumentIdentifier,
        position: Position,
        macros_dump: Optional[list[Macro]] = None,
    ) -> Optional[Union[Macro, str]]: ...

    def get_macro_under_cursor(
        self,
        *,
        spec: Optional[Specfile] = None,
        text_document: Optional[TextDocumentIdentifier] = None,
        position: Position,
        macros_dump: Optional[list[Macro]] = None,
    ) -> Optional[Union[Macro, str]]:
        """Find the macro in the text document or spec under the cursor. If the text
        document is not a spec or there is no macro under the cursor, then ``None``
        is returned. If the symbol under the cursor looks like a macro and it is
        present in ``macros_dump``, then the respective ``Macro`` object is
        returned. If the symbol under the cursor looks like a macro, but is not in
        ``macros_dump``, then the symbol is returned as a string.

        If ``macros_dump`` is ``None``, then the system rpm macros are
        loaded. Passing a list (even an empty list) ensures that no macros are
        loaded.

        """
        if text_document is not None:
            path = self._spec_path_from_uri(text_document.uri)
            if not path:
                return None
            try:
                spec = Specfile(path)
            except RPMException as rpm_exc:
                LOGGER.debug("Failed to parse spec %s, got %s", path, rpm_exc)
                return None

        assert spec

        with spec.lines() as lines:
            if position.line < 0 or position.line >= len(lines):
                return None

            if position.character < 0:
                return None

            symbol = get_macro_string_at_position(
                lines[position.line], position.character
            )
            if not symbol:
                return None

            for macro in macros_dump if macros_dump is not None else Macros.dump():
                if macro.name == symbol:
                    return macro

            return symbol


def create_rpm_lang_server(
    container_mount_path: Optional[str] = None,
) -> RpmSpecLanguageServer:
    rpm_spec_server = RpmSpecLanguageServer(container_mount_path)

    @rpm_spec_server.feature(INITIALIZE)
    def capture_client_info(
        server: RpmSpecLanguageServer, params: InitializeParams
    ) -> None:
        """Capture client info for VS Code"""
        server._client_info = params.client_info

    def did_open_or_save(
        server: RpmSpecLanguageServer,
        param: Union[DidOpenTextDocumentParams, DidSaveTextDocumentParams],
    ) -> None:
        LOGGER.debug("open or save event")
        if not (spec := server.spec_from_text_document(param.text_document)):
            return None

        LOGGER.debug("Saving parsed spec for %s", param.text_document.uri)
        server.spec_files[param.text_document.uri] = SpecSections.parse(spec)

    rpm_spec_server.feature(TEXT_DOCUMENT_DID_OPEN)(did_open_or_save)
    rpm_spec_server.feature(TEXT_DOCUMENT_DID_SAVE)(did_open_or_save)

    @rpm_spec_server.feature(TEXT_DOCUMENT_DID_CLOSE)
    def did_close(
        server: RpmSpecLanguageServer, param: DidCloseTextDocumentParams
    ) -> None:
        if param.text_document.uri in server.spec_files:
            del server.spec_files[param.text_document.uri]

    @rpm_spec_server.feature(TEXT_DOCUMENT_DID_CHANGE)
    def did_change(
        server: RpmSpecLanguageServer, param: DidChangeTextDocumentParams
    ) -> None:
        LOGGER.debug("Text document %s changed", (uri := param.text_document.uri))

        if spec := spec_from_text(
            server.workspace.text_documents[uri].source, os.path.basename(uri)
        ):
            server.spec_files[uri] = SpecSections.parse(spec)
            LOGGER.debug("Updated the spec for %s", uri)

    @rpm_spec_server.feature(
        TEXT_DOCUMENT_COMPLETION,
        CompletionOptions(trigger_characters=rpm_spec_server.trigger_characters),
    )
    def complete_macro_name(
        server: RpmSpecLanguageServer, params: CompletionParams
    ) -> CompletionList:
        if not (
            spec_sections := server.spec_sections_from_cache_or_file(
                text_document=params.text_document
            )
        ):
            return CompletionList(is_incomplete=False, items=[])

        trigger_char = (
            None if params.context is None else params.context.trigger_character
        )

        # The token in front of the cursor is replaced via textEdit, so that
        # the result does not depend on the client's idea of word boundaries
        # (which usually do not include the %). The items are also
        # pre-filtered by the already typed prefix; if that removes anything,
        # the list is marked as incomplete so that the client re-queries
        # once the prefix changes.
        token = server.completion_token_at(params.text_document, params.position)
        LOGGER.debug("Completing token %s", token)
        if token is None:
            LOGGER.debug("Not completing after an escaped %%")
            return CompletionList(is_incomplete=False, items=[])

        # A name after a % can only be a macro, no matter which section we are
        # in or which character triggered the completion: the first letters of
        # tags are trigger characters too, so typing %B is reported as
        # triggered by B.
        if token.prefix:
            LOGGER.debug("Sending macro completions for prefix %s", token.prefix)
            items, _ = server.macro_completions(
                with_percent=trigger_char != "%", token=token
            )
            # Always incomplete: clients usually ignore the case when they
            # filter a complete list themselves and would offer %make_build
            # for %MA.
            return CompletionList(is_incomplete=True, items=items)

        # we are *not* in the preamble or a %package foobar section
        # only complete macros
        if not (
            cur_sect := spec_sections.section_under_cursor(params.position)
        ) or not cur_sect.name.startswith("package"):
            # also if we have no completion context, just send macros and if we
            # have it, only send them if this was triggered by a %
            LOGGER.debug(
                "Sending completions for outside the package section with "
                "trigger_character %s",
                trigger_char,
            )
            if (trigger_char and trigger_char == "%") or trigger_char is None:
                items, filtered = server.macro_completions(
                    with_percent=trigger_char is None, token=token
                )
                return CompletionList(is_incomplete=filtered, items=items)
            return CompletionList(is_incomplete=False, items=[])

        # we are in a package section => we can return preamble and dependency
        # tags as completion items too

        # return everything if we have no trigger character
        if trigger_char is None:
            LOGGER.debug(
                "Sending completions for %package/preamble without a trigger_character"
            )
            items, filtered = server.macro_completions(with_percent=True, token=token)
            tags, tags_filtered = server.tag_completions(token)
            return CompletionList(
                is_incomplete=filtered or tags_filtered, items=tags + items
            )

        if trigger_char == "%":
            LOGGER.debug("Sending completions for %package/premable triggered by %")
            items, filtered = server.macro_completions(with_percent=False, token=token)
            return CompletionList(is_incomplete=filtered, items=items)
        else:
            LOGGER.debug(
                "Sending completions for %package/premable triggered by %s",
                trigger_char,
            )
            # the trigger character should be part of the token, fall back to
            # it if the document is not in sync
            items, filtered = server.tag_completions(token, trigger_char)
            return CompletionList(is_incomplete=filtered, items=items)

    @rpm_spec_server.feature(TEXT_DOCUMENT_DOCUMENT_SYMBOL)
    def spec_symbols(
        server: RpmSpecLanguageServer,
        param: DocumentSymbolParams,
    ) -> Optional[Union[list[DocumentSymbol], list[SymbolInformation]]]:
        if not (
            spec_sections := server.spec_sections_from_cache_or_file(
                text_document=param.text_document
            )
        ):
            return None

        return spec_sections.to_document_symbols()

    @rpm_spec_server.feature(TEXT_DOCUMENT_DEFINITION)
    def find_macro_definition(
        server: RpmSpecLanguageServer,
        param: DefinitionParams,
    ) -> Optional[Union[Location, list[Location], list[LocationLink]]]:
        # get the in memory spec if available
        if not (
            spec_sections := server.spec_sections_from_cache_or_file(
                param.text_document
            )
        ):
            return None

        macro_under_cursor = server.get_macro_under_cursor(
            spec=spec_sections.spec, position=param.position, macros_dump=server.macros
        )

        if not macro_under_cursor:
            return None

        macro_name = (
            macro_under_cursor
            if isinstance(macro_under_cursor, str)
            else macro_under_cursor.name
        )
        macro_level = (
            MacroLevel.SPEC
            if isinstance(macro_under_cursor, str)
            else macro_under_cursor.level
        )

        def find_macro_define_in_spec(file_contents: str) -> list[re.Match[str]]:
            """Searches for the definition of the macro ``macro_under_cursor``
            as it would appear in a spec file, i.e.: ``%global macro`` or
            ``%define macro``.

            """
            regex = re.compile(
                rf"^([\t \f]*)(%(?:global|define))([\t \f]+)({macro_name})",
                re.MULTILINE,
            )
            return list(regex.finditer(file_contents))

        def find_macro_in_macro_file(file_contents: str) -> list[re.Match[str]]:
            """Searches for the definition of the macro ``macro_under_cursor``
            as it would appear in a rpm macros file, i.e.: ``%macro …``.

            """
            regex = re.compile(
                rf"^([\t \f]*)(%{macro_name})([\t \f]+)(\S+)", re.MULTILINE
            )
            return list(regex.finditer(file_contents))

        def find_preamble_definition_in_spec(
            file_contents: str,
        ) -> list[re.Match[str]]:
            regex = re.compile(
                rf"^([\t \f]*)({macro_name}):([\t \f]+)(\S*)",
                re.MULTILINE | re.IGNORECASE,
            )
            if (m := regex.search(file_contents)) is None:
                return []
            return [m]

        define_matches, file_uri = [], None

        # macro is defined in the spec file
        if macro_level == MacroLevel.GLOBAL:
            if not (
                define_matches := find_macro_define_in_spec(str(spec_sections.spec))
            ):
                return None

            file_uri = param.text_document.uri

        # macro is something like %version, %release, etc.
        elif macro_level == MacroLevel.SPEC:
            if not (
                define_matches := find_preamble_definition_in_spec(
                    str(spec_sections.spec)
                )
            ):
                return None
            file_uri = param.text_document.uri

        # the macro comes from a macro file
        #
        # We have now two options, either it is provided by a rpm package. Then
        # there will be a package providing `rpm_macro($NAME)`. If that is the
        # case, then we query the rpm db for all files provided by all packages
        # providing this symbol and look for the macro definition in all files
        # that are in %_rpmmacrodir (nothing else will be loaded by rpm)
        #
        # If this yields nothing, then the macro most likely comes from the
        # builtin macros file of rpm (_should_ be in %_rpmconfigdir/macros) so
        # we retry the search in that file.
        elif macro_level == MacroLevel.MACROFILES:
            MACROS_DIR = rpm.expandMacro("%_rpmmacrodir")
            ts = rpm.TransactionSet()

            # search in packages
            for pkg in ts.dbMatch("provides", f"rpm_macro({macro_name})"):
                for f in rpm.files(pkg):
                    if f.name.startswith(MACROS_DIR):
                        with open(f.name) as macro_file_f:
                            if define_matches := find_macro_in_macro_file(
                                macro_file_f.read(-1)
                            ):
                                file_uri = f"file://{f.name}"
                                break

            # we didn't find a match
            # => the macro can be from %_rpmconfigdir/macros (no provides
            #    generated for it)
            if not define_matches:
                fname = rpm.expandMacro("%_rpmconfigdir") + "/macros"
                with open(fname) as macro_file_f:
                    if define_matches := find_macro_in_macro_file(
                        macro_file_f.read(-1)
                    ):
                        file_uri = f"file://{fname}"

        if define_matches and file_uri:
            return [
                Location(
                    uri=file_uri,
                    range=Range(
                        start := position_from_match(define_match),
                        Position(
                            line=start.line,
                            character=(
                                start.character
                                + define_match.end()
                                - define_match.start()
                            ),
                        ),
                    ),
                )
                for define_match in define_matches
            ]

        return None

    @rpm_spec_server.feature(TEXT_DOCUMENT_HOVER)
    def expand_macro(
        server: RpmSpecLanguageServer, params: HoverParams
    ) -> Optional[Hover]:
        if spec_sections := server.spec_files.get(params.text_document.uri, None):
            macro = server.get_macro_under_cursor(
                spec=spec_sections.spec,
                position=params.position,
                macros_dump=server.macros,
            )
        else:
            macro = server.get_macro_under_cursor(
                text_document=params.text_document,
                position=params.position,
                macros_dump=server.macros,
            )

        LOGGER.debug("Got macro '%s' at position %s", macro, params.position)

        # not a macro
        if not macro:
            return None

        if isinstance(macro, str):
            if not macro.startswith("%"):
                macro = f"%{macro}"

            try:
                if spec_sections:
                    expanded = spec_sections.spec.expand(macro)
                else:
                    path = server._spec_path_from_uri(params.text_document.uri)
                    if not path:
                        return None
                    spec = Specfile(path)
                    expanded = spec.expand(macro)

                LOGGER.debug("Expanded '%s' to '%s'", macro, expanded)
                if expanded == macro:
                    return None
                return Hover(
                    contents=MarkupContent(
                        value=f"```bash\n{expanded}\n```", kind=MarkupKind.Markdown
                    )
                )
            except RPMException:
                return None

        assert isinstance(macro, Macro)
        if macro.level == MacroLevel.BUILTIN:
            return Hover(contents="builtin")

        try:
            expanded_macro = Macros.expand(macro.body)
            formatted_macro = f"```bash\n{expanded_macro}\n```"
            contents = MarkupContent(kind=MarkupKind.Markdown, value=formatted_macro)
            return Hover(contents)
        except RPMException:
            return Hover(contents=macro.body)

    return rpm_spec_server
