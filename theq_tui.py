"""Terminal UI for theq_to_tidal.py: review songs before they are added.

Two tabs:

  * To add     - every track the script would add, all checked. Uncheck the
                 ones you do not want; they are remembered and never offered
                 again.
  * Not found  - songs TIDAL search could not match. Press Enter to search
                 TIDAL yourself and pick a track, or `i` to ignore the song
                 from now on.

The UI knows nothing about TIDAL: the caller passes a search function and a
function that labels a result. Requires textual (pip install textual).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from rich.markup import escape
from rich.segment import Segment
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import (
    Footer,
    Header,
    Input,
    OptionList,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)
from textual.widgets._toggle_button import ToggleButton
from textual.widgets.option_list import Option, OptionDoesNotExist
from textual.widgets.selection_list import Selection


@dataclass
class Candidate:
    """A track the script wants to add."""

    label: str


@dataclass
class Missing:
    """A song TIDAL could not match. The UI fills in match/ignored."""

    label: str  # "Artist - Title", as shown in the list
    query: str  # what the search box starts with
    match: Any = None  # the track picked in the search screen
    match_label: str = ""
    ignored: bool = False


@dataclass
class Review:
    """What the user decided. Indexes refer to the lists passed in."""

    keep: list[int] = field(default_factory=list)  # candidates to add
    rejected: list[int] = field(default_factory=list)  # candidates unchecked
    matched: list[int] = field(default_factory=list)  # missing, picked and kept
    ignored: list[int] = field(default_factory=list)  # missing, to ignore


class CheckList(SelectionList[str]):
    """A SelectionList whose unchecked rows show an empty box, not a dim X."""

    DEFAULT_CSS = """
    CheckList > .selection-list--button-selected,
    CheckList > .selection-list--button-selected-highlighted {
        text-style: bold;
    }
    """

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        try:
            option = self.get_option_at_index(self.scroll_offset.y + y)
        except OptionDoesNotExist:
            return strip
        if option.value in self.selected:
            return strip
        # Segments are: box left, X, box right, space, prompt...
        segments = list(strip)
        if len(segments) > 1 and segments[1].text == ToggleButton.BUTTON_INNER:
            text = " " * len(ToggleButton.BUTTON_INNER)
            segments[1] = Segment(text, segments[1].style)
        return Strip(segments, strip.cell_length)


SearchFn = Callable[[str], list]
LabelFn = Callable[[Any], str]


class SearchScreen(ModalScreen):
    """Search TIDAL for one missing song. Dismisses with a track or None."""

    BINDINGS = [
        Binding("escape", "dismiss(None)", "Back"),
        Binding("down", "focus_results", "Results", show=False),
    ]

    DEFAULT_CSS = """
    SearchScreen { align: center middle; }
    SearchScreen > Vertical {
        width: 90%; height: 80%;
        border: thick $accent; background: $surface; padding: 0 1;
    }
    SearchScreen #song { text-style: bold; padding: 1 0 0 0; }
    SearchScreen #status { color: $text-muted; height: 1; }
    SearchScreen OptionList { height: 1fr; }
    """

    def __init__(self, missing: Missing, search: SearchFn, label: LabelFn):
        super().__init__()
        self.missing = missing
        self.search_fn = search
        self.label_fn = label
        self.results: list = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"Find: {escape(self.missing.label)}", id="song")
            yield Input(value=self.missing.query, placeholder="artist and title")
            yield Static("Enter to search, then pick a result. Esc to go back.", id="status")
            yield OptionList(id="results")

    def on_mount(self) -> None:
        self.run_search(self.missing.query)

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        if event.value.strip():
            self.run_search(event.value.strip())

    def run_search(self, query: str) -> None:
        self.query_one("#status", Static).update(f"Searching for '{escape(query)}'…")
        self.query_one("#results", OptionList).clear_options()
        self._search(query)

    @work(thread=True, exclusive=True)
    def _search(self, query: str) -> None:
        try:
            results = self.search_fn(query)
            labels = [self.label_fn(t) for t in results]
            error = None
        except (Exception, SystemExit) as exc:  # network, rate limit give-up
            results, labels, error = [], [], str(exc)
        self.app.call_from_thread(self._show, query, results, labels, error)

    def _show(self, query: str, results: list, labels: list[str], error) -> None:
        self.results = results
        status = self.query_one("#status", Static)
        options = self.query_one("#results", OptionList)
        options.clear_options()
        if error:
            status.update(f"[red]Search failed:[/] {escape(error)}")
            return
        options.add_options(Option(escape(label)) for label in labels)
        if results:
            status.update(
                f"{len(results)} results for '{escape(query)}'. "
                "Enter picks one; edit the search above to try again."
            )
            options.highlighted = 0
            options.focus()
        else:
            status.update(f"No results for '{escape(query)}'. Edit the search and press Enter.")

    def action_focus_results(self) -> None:
        if self.results:
            self.query_one("#results", OptionList).focus()

    @on(OptionList.OptionSelected, "#results")
    def picked(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(self.results[event.option_index])


class ReviewApp(App):
    """Returns a Review from run(), or None if the user quit."""

    TITLE = "The Q → TIDAL"

    BINDINGS = [
        Binding("s", "save", "Save & add"),
        Binding("q", "quit_app", "Quit, change nothing"),
        Binding("1", "tab('add')", "To add"),
        Binding("2", "tab('missing')", "Not found"),
    ]

    DEFAULT_CSS = """
    .help { color: $text-muted; padding: 0 1; height: auto; }
    SelectionList, OptionList { height: 1fr; }
    """

    def __init__(
        self,
        candidates: list[Candidate],
        missing: list[Missing],
        search: SearchFn,
        label: LabelFn,
        dry_run: bool = False,
    ):
        super().__init__()
        self.candidates = candidates
        self.missing = missing
        self.search_fn = search
        self.label_fn = label
        self.dry_run = dry_run
        if dry_run:
            self.sub_title = "dry run: choices are saved, nothing is added"

    # -- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        initial = "add" if self.candidates or not self.missing else "missing"
        with TabbedContent(initial=initial):
            with TabPane(f"To add ({len(self.candidates)})", id="add"):
                yield Static(
                    "Space toggles a song. Unchecked songs are never offered again. "
                    "[b]a[/] check all, [b]n[/] uncheck all.",
                    classes="help",
                )
                yield CheckList(
                    *(
                        Selection(escape(c.label), f"c:{i}", True)
                        for i, c in enumerate(self.candidates)
                    ),
                    id="add-list",
                )
            with TabPane(f"Not found ({len(self.missing)})", id="missing"):
                yield Static(
                    "[b]Enter[/] searches TIDAL for the song. [b]i[/] ignores it from now on, "
                    "[b]x[/] clears a match or ignore.",
                    classes="help",
                )
                yield OptionList(
                    *(Option(self._missing_prompt(m)) for m in self.missing),
                    id="missing-list",
                )
        yield Footer()

    def on_mount(self) -> None:
        self._focus_tab_list()

    @staticmethod
    def _missing_prompt(m: Missing) -> str:
        if m.ignored:
            return f"[dim]✗ {escape(m.label)}  (ignore from now on)[/]"
        if m.match is not None:
            return f"[green]✓[/] {escape(m.label)}  [green]→ {escape(m.match_label)}[/]"
        return f"? {escape(m.label)}"

    def _refresh_missing(self, index: int) -> None:
        options = self.query_one("#missing-list", OptionList)
        options.replace_option_prompt_at_index(index, self._missing_prompt(self.missing[index]))

    def _focus_tab_list(self) -> None:
        tab = self.query_one(TabbedContent).active
        self.query_one("#add-list" if tab == "add" else "#missing-list").focus()

    @on(TabbedContent.TabActivated)
    def tab_changed(self) -> None:
        self._focus_tab_list()

    # -- actions ----------------------------------------------------------

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    def key_a(self) -> None:
        if self.query_one(TabbedContent).active == "add":
            self.query_one("#add-list", SelectionList).select_all()

    def key_n(self) -> None:
        if self.query_one(TabbedContent).active == "add":
            self.query_one("#add-list", SelectionList).deselect_all()

    def _highlighted_missing(self) -> int | None:
        if self.query_one(TabbedContent).active != "missing":
            return None
        return self.query_one("#missing-list", OptionList).highlighted

    def key_i(self) -> None:
        index = self._highlighted_missing()
        if index is None:
            return
        m = self.missing[index]
        m.ignored = not m.ignored
        if m.ignored and m.match is not None:
            self._set_match(index, None)
        self._refresh_missing(index)

    def key_x(self) -> None:
        index = self._highlighted_missing()
        if index is None:
            return
        self.missing[index].ignored = False
        self._set_match(index, None)
        self._refresh_missing(index)

    @on(OptionList.OptionSelected, "#missing-list")
    def search_missing(self, event: OptionList.OptionSelected) -> None:
        index = event.option_index
        m = self.missing[index]

        def done(track) -> None:
            if track is None:
                return
            m.ignored = False
            self._set_match(index, track)
            self._refresh_missing(index)

        self.push_screen(SearchScreen(m, self.search_fn, self.label_fn), done)

    def _set_match(self, index: int, track) -> None:
        """Pick (or clear) a match and mirror it in the To add list."""
        m = self.missing[index]
        add_list = self.query_one("#add-list", SelectionList)
        value = f"m:{index}"
        had = m.match is not None
        m.match = track
        m.match_label = self.label_fn(track) if track is not None else ""
        if had:
            # SelectionList has no remove-by-value in every version; rebuild.
            options = [
                add_list.get_option_at_index(i) for i in range(add_list.option_count)
            ]
            selected = set(add_list.selected)
            add_list.clear_options()
            for option in options:
                if option.value != value:
                    add_list.add_option(
                        Selection(option.prompt, option.value, option.value in selected)
                    )
        if track is not None:
            add_list.add_option(
                Selection(escape(f"{m.label}  →  {m.match_label}  (picked)"), value, True)
            )
        added = add_list.option_count
        self.query_one(TabbedContent).get_tab("add").label = f"To add ({added})"

    def action_save(self) -> None:
        selected = set(self.query_one("#add-list", SelectionList).selected)
        review = Review()
        for i in range(len(self.candidates)):
            (review.keep if f"c:{i}" in selected else review.rejected).append(i)
        for i, m in enumerate(self.missing):
            if m.ignored:
                review.ignored.append(i)
            elif m.match is not None and f"m:{i}" in selected:
                review.matched.append(i)
        self.exit(review)

    def action_quit_app(self) -> None:
        self.exit(None)


def review(
    candidates: list[Candidate],
    missing: list[Missing],
    search: SearchFn,
    label: LabelFn,
    dry_run: bool = False,
) -> Review | None:
    """Show the review UI. Returns the user's choices, or None if they quit."""
    return ReviewApp(candidates, missing, search, label, dry_run).run()
