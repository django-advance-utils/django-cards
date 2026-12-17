"""A treegrid the server draws again keeps the reader's place, and its filters narrow it together.

A page that changes some of a grid's rows sends treegrid_snapshot_state and then the card drawn
afresh, and the new grid's init puts back what the snapshot kept. It kept the rows opened and
ticked, the row picked and the scroll, and nothing else: the facets, the column filters, the
search, the page of a paged grid and the rows ticked on its other pages were all lost, so a
reader working through a filtered list was sent back to the top of all of it. And a paged
grid's restore ticked its rows without events, so the select handler never counted them: the
boxes showed ticked while the count read nothing and a needs_selection button stayed disabled.

The command is shared by every grid on the page, so each grid's registry entry now hands over
what only the grid's own closure holds (snapshotState), and init puts each piece back as its
control is drawn.

The three filters also never composed. On a paged grid the column filters filtered alone, and
clearing them dropped the facets and the search while their controls still showed them; on a
grid that is not paged each filtered alone, so the control used last won. Now every handler
changes its own state and calls _applyFilters, which builds one test from all three.

The behaviour is checked in a browser against the example page (cards_examples:
treegrid_keeps_place). What is pinned here is the page and its Redraw, that the shared script
keeps each piece where the snapshot and init reach it, and -- in node, where it is on the path --
the composed filter and the selection restore run over plain rows with the page stubbed out.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase

from cards_examples.tests import FACTORY
from cards_examples.tests.test_treegrid import TreegridViewTestMixin
from cards_examples.tests.test_treegrid_filtered_selection import _block
from cards_examples.views.treegrid import TreegridKeepsPlaceExample


def _shared_script():
    """The behaviour every grid on the page shares, emitted once, as the page carries it."""
    request = RequestFactory().get('/treegrid/keeps-place/')
    request.user = AnonymousUser()
    response = TreegridKeepsPlaceExample.as_view()(request)
    response.render()
    html = response.content.decode()
    start = html.index(FACTORY)
    return html[start:html.index('</script>', start)]


def _function(script, name):
    """A function declared in the grid's closure, whole: from `function` to its closing brace."""
    header = re.search(r'^ {4}function ' + re.escape(name) + r'\([^)]*\) \{', script, re.M)
    if header is None:
        raise AssertionError(f'function {name} is not declared in the closure')
    body = _block(script[header.start():], header.group(0).strip())
    return script[header.start():header.end()] + body + '}'


class TestTheExamplePage(TreegridViewTestMixin, TestCase):
    view_class = TreegridKeepsPlaceExample

    def test_both_grids_render_with_every_filter_and_a_redraw(self):
        html = self._markup_only(self._render())
        for card, select_all in (('kept_tree', 'select_all'), ('kept_paged', 'select_all_pages')):
            with self.subTest(card=card):
                self.assertIn(f'id="{card}_slot"', html)
                self.assertIn(f'id="{card}_table"', html)
                self.assertIn(f'id="{card}_{select_all}"', html)
                self.assertIn(f'id="{card}_filter_input"', html)
                self.assertIn(f'id="{card}_js_filter_panel"', html)
                self.assertIn(f'id="{card}_select_count"', html)
                self.assertRegex(html, rf'data-action="redraw" data-card="{card}"')
                self.assertRegex(html, rf'data-action="add" data-card="{card}" data-needs-selection="1" disabled')
        self.assertEqual(html.count('<tr class="treegrid-column-filters">'), 2)
        self.assertIn('id="kept_paged_pagination"', html)

    def _redraw(self, card):
        view = TreegridKeepsPlaceExample()
        view.request = RequestFactory().post('/')
        view.request.user = AnonymousUser()
        return json.loads(getattr(view, f'button_{card}_redraw')().content)

    def test_redraw_notes_the_place_then_sends_the_card_drawn_again(self):
        """In that order: the commands run in turn, so the note is taken from the grid on screen."""
        for card, other in (('kept_tree', 'kept_paged'), ('kept_paged', 'kept_tree')):
            with self.subTest(card=card):
                snapshot, html = self._redraw(card)
                self.assertEqual(snapshot, {'function': 'treegrid_snapshot_state', 'card': card})
                self.assertEqual(html['function'], 'html')
                self.assertEqual(html['selector'], f'#{card}_slot')
                self.assertIn(f'id="{card}_table"', html['html'])
                self.assertNotIn(f'id="{other}_table"', html['html'])
                # The card's own scripts come with it, so the new grid builds itself.
                self.assertIn('window._treegridInit(cfg);', html['html'])


class TestTheSnapshotKeepsThePlace(TestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = _shared_script()

    def test_the_registry_entry_hands_over_the_grids_own_state(self):
        registry = _block(self.script, 'window._treegridRegistry[CARD_CODE] = {')
        self.assertIn('snapshotState: _snapshotState', registry)

    def test_the_grids_state_is_every_filter_the_page_and_the_ticks_on_every_page(self):
        body = _function(self.script, '_snapshotState')
        # A copy: the facets are an object of objects, and the grid goes on changing them.
        self.assertIn('facets: $.extend(true, {}, _jsFilterActive),', body)
        # Each column filter's value, by the field of the column it filters.
        self.assertIn("$('#' + CARD_CODE + '_table .treegrid-col-filter').each(", body)
        self.assertIn("if (val) columns[_columnKey($(this).data('col-idx'))] = val;", body)
        self.assertIn('columns: columns,', body)
        # The search in force, not whatever is half typed in the box.
        self.assertIn('search: _searchTerm,', body)
        self.assertIn('page: _currentPage,', body)
        self.assertIn('pagedSelected: $.extend({}, _pagedSelectedKeys),', body)
        self.assertIn('childSelectionCounts: $.extend({}, _childSelectionCounts)', body)

    def test_the_command_asks_the_grid_when_it_can(self):
        command = _block(self.script, 'ajax_helpers.command_functions.treegrid_snapshot_state = function (command) {')
        self.assertIn('var reg = window._treegridRegistry[command.card];', command)
        self.assertIn('if (reg && reg.snapshotState) state.place = reg.snapshotState();', command)
        self.assertIn('window._treegridState[command.card] = state;', command)
        # What it kept before is still kept.
        for kept in ('expanded: expanded', 'selected: selected', 'activeKey: activeKey', 'scrollTop:'):
            self.assertIn(kept, command)


class TestInitPutsThePlaceBack(TestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.init = _block(_shared_script(), 'init: function(event, data) {')

    def _at(self, text):
        self.assertIn(text, self.init)
        return self.init.index(text)

    def test_the_facets_are_set_before_their_checkboxes_are_drawn(self):
        """buildJsFilters ticks each checkbox from _jsFilterActive."""
        self.assertLess(self._at('if (place) _jsFilterActive = $.extend(true, {}, place.facets);'),
                        self._at('buildJsFilters();'))

    def test_the_column_filters_go_back_once_a_select_has_its_options(self):
        """And before a swatch dropdown is labelled, which reads the value from its hidden input."""
        restore = self._at('if (place) _restoreColumnFilters(place.columns || {});')
        self.assertLess(self._at('_populateAutoFilters();'), restore)
        self.assertLess(restore, self._at('_populateHtmlFilters();'))
        # A swatch value its menu no longer offers is let go once the menu is filled.
        self.assertLess(self._at('_populateHtmlFilters();'), self._at('_dropUnofferedHtmlFilters();'))

    def test_the_search_goes_back_into_the_box_and_into_force(self):
        self.assertLess(self._at("_searchTerm = place.search || '';"),
                        self._at("$('#' + CARD_CODE + '_filter_input').val(_searchTerm);"))

    def test_the_filters_are_applied_once_together(self):
        self.assertEqual(self.init.count('_applyFilters();'), 1)
        self.assertLess(self._at("$('#' + CARD_CODE + '_filter_input').val(_searchTerm);"),
                        self._at('_applyFilters();'))
        # And only when there is something to apply: a grid redrawn with no filter on is left as drawn.
        self.assertLess(self._at('var restored = _filterState();'),
                        self._at('if (restored.cols.length || restored.facets || restored.search) _applyFilters();'))

    def test_the_paged_selection_then_the_page_come_back(self):
        apply = self._at('_applyFilters();')
        selection = self._at('if (PAGINATION && CHECKBOX) _restorePagedSelection(place);')
        last_page = self._at('var lastPage = Math.max(1, Math.ceil(_activeNodes().length / _pageSize));')
        page = self._at('_loadPage(Math.min(Math.max(1, parseInt(place.page, 10) || 1), lastPage));')
        # The page is counted under the filter put back, and its rows are ticked from the
        # selection put back.
        self.assertLess(apply, selection)
        self.assertLess(selection, last_page)
        self.assertLess(last_page, page)
        # All before the rows opened, ticked and picked, which are on the page loaded.
        self.assertLess(page, self._at('saved.expanded.forEach('))

    def test_the_form_field_is_read_back_before_a_row_is_ticked(self):
        """A row ticked with events writes the field: read after, the edits, reorders and moves it held were lost."""
        read = self._at('var parsedField = FORM_FIELD ? _readFormField() : null;')
        for tick in ('_applyFilters();', '_loadPage(Math.min(', 'ticks.forEach(function (k) {'):
            self.assertLess(read, self._at(tick))
        self.assertNotIn('JSON.parse', self.init)
        body = _function(_shared_script(), '_readFormField')
        for kept in ('_ffEdits[edit.key', '_ffReorders[reorder.parent_key', '_ffMoves = parsedField.moves;'):
            self.assertIn(kept, body)

    def test_expand_all_opens_the_rows_of_the_page_put_back(self):
        """A paged grid's page is loaded afresh, its rows closed: opened before it, they were closed again."""
        self.assertEqual(self.init.count('data.tree.expandAll(true);'), 2)
        paged = self._at('if (EXPAND_ALL && PAGINATION) data.tree.expandAll(true);')
        self.assertLess(self._at('_loadPage(Math.min('), paged)
        self.assertLess(paged, self._at('saved.expanded.forEach('))

    def test_a_grid_not_paged_is_opened_before_its_filters_go_back(self):
        """fancytree marks each group a filter opens and closes it when the filter is cleared: a group opened only by
        the filter put back, one the snapshot never saw open, closed on Clear."""
        unpaged = self._at('if (EXPAND_ALL && !PAGINATION) data.tree.expandAll(true);')
        self.assertLess(self._at('_populateHtmlFilters();'), unpaged)
        self.assertLess(unpaged, self._at('_applyFilters();'))

    def test_a_hidden_facet_value_no_row_holds_is_let_go_before_the_filters_apply(self):
        self.assertLess(self._at('buildJsFilters();'), self._at('if (place) _dropUnofferedFacets();'))
        self.assertLess(self._at('if (place) _dropUnofferedFacets();'), self._at('var restored = _filterState();'))

    def test_only_a_grid_paged_in_memory_is_put_back_on_its_page(self):
        """A grid of url data holds no rows in memory, and loading a page of them would empty it."""
        self.assertLess(self._at('if (PAGINATION && _allNodes.length) {'), self._at('var lastPage ='))

    def test_a_paged_grids_ticks_go_through_its_selected_keys(self):
        """Ticked without events, they were never counted: the boxes ticked, the count empty."""
        rows = self.init[self._at('if (PAGINATION && CHECKBOX) {'):self._at('} else {\n')]
        self.assertNotIn('noEvents', rows)
        # The rows on screen are ticked from _pagedSelectedKeys -- or, from a snapshot without the
        # grid's state, from the rows it had ticked -- as a click ticks them, so the select handler
        # adds each to _pagedSelectedKeys.
        self.assertIn('var ticks = place ? Object.keys(_pagedSelectedKeys) : saved.selected;', rows)
        self.assertIn('if (n && !n.isSelected()) n.setSelected(true);', rows)
        # A grid that is not paged keeps ticking without events, and is told the count after.
        unpaged = self.init[self._at('} else {\n'):self._at('if (saved.activeKey) {')]
        self.assertIn('if (n) n.setSelected(true, {noEvents: true});', unpaged)
        self.assertGreater(self.init.index('if (CHECKBOX) updateSelectCount();'), self._at('if (saved.activeKey) {'))

    def test_a_paged_selection_drops_keys_its_own_rows_no_longer_hold(self):
        body = _function(_shared_script(), '_restorePagedSelection')
        self.assertIn("if (DATA_MODE === 'static') {", body)
        self.assertIn('var known = _staticKeys(STATIC_DATA, Object.create(null));', body)
        self.assertIn('_pagedSelectedKeys = selected;', body)
        self.assertIn('_childSelectionCounts = counts;', body)
        self.assertIn('_staticKeys(n.children, into);', _function(_shared_script(), '_staticKeys'))

    def test_a_select_is_given_only_a_value_it_offers(self):
        body = _function(_shared_script(), '_restoreColumnFilters')
        self.assertIn("if ($el.is('select') && !$el.find('option').filter(function() "
                      "{ return this.value === val; }).length) return;", body)


class TestTheFiltersCompose(TestCase):
    """Every filter control goes through _applyFilters, which is the only thing that filters."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.script = _shared_script()
        cls.apply = _function(cls.script, '_applyFilters')

    def _handler(self, opener):
        return _block(self.script, opener)

    def test_every_filter_control_applies_all_three(self):
        handlers = {
            'column filter': "$('#' + CARD_CODE + '_table').on('keyup change', '.treegrid-col-filter', function() {",
            'facet checkbox': "$('#' + CARD_CODE + '_js_filter_panel').on('change', 'input[type=\"checkbox\"]', "
                              "function() {",
            'facet All': "$('#' + CARD_CODE + '_js_filter_panel').on('click', '.treegrid-jsf-clear-field', "
                         "function(e) {",
            'facet None': "$('#' + CARD_CODE + '_js_filter_panel').on('click', '.treegrid-jsf-deselect-field', "
                          "function(e) {",
            'search': 'function applyFilter() {',
            'search Clear': "$('#' + CARD_CODE + '_filter_clear').on('click', function() {",
        }
        for name, opener in handlers.items():
            with self.subTest(handler=name):
                handler = self._handler(opener)
                self.assertIn('_applyFilters();', handler)
                for own in ('filterNodes(', '_applyPaginatedFilter(', 'clearFilter()', '_clearPaginatedFilter()'):
                    self.assertNotIn(own, handler)

    def test_nothing_else_filters(self):
        """One call each, all in _applyFilters: no handler can filter by its own test again."""
        for call in ('.filterNodes(', '_applyPaginatedFilter(function', '.clearFilter();', '_clearPaginatedFilter();'):
            with self.subTest(call=call):
                self.assertEqual(self.script.count(call), 1)
                self.assertIn(call, self.apply)
        self.assertNotIn('_applyJsFilters', self.script)

    def test_the_search_sets_what_is_in_force_and_clear_takes_it_away(self):
        self.assertIn("_searchTerm = String($('#' + CARD_CODE + '_filter_input').val() || '').trim();",
                      self._handler('function applyFilter() {'))
        clear = self._handler("$('#' + CARD_CODE + '_filter_clear').on('click', function() {")
        self.assertIn("_searchTerm = '';", clear)

    def test_the_test_is_built_from_every_control(self):
        state = _function(self.script, '_filterState')
        self.assertIn('cols: _columnFilters(), facets: _hasActiveJsFilters(),', state)
        self.assertIn('search: search, lower: search.toLowerCase()', state)
        passes = _function(self.script, '_nodePassesFilters')
        self.assertIn('if (state.cols.length && !_nodeMatchesColFilters(node, state.cols)) return false;', passes)
        self.assertIn('return !state.facets || _nodeMatchesJsFilters(node);', passes)

    def test_each_kind_of_grid_keeps_its_own_search(self):
        """A paged grid's search matches every value a row holds; fancytree's, the title, marked."""
        self.assertIn('return _nodePassesFilters(n, state) && (!state.search || _nodeMatchesGlobal(n, state.lower));',
                      self.apply)
        unpaged = self.apply[self.apply.index('tree.filterNodes(function(node) {'):]
        self.assertIn('if (!_nodePassesFilters(node, state)) return false;', unpaged)
        self.assertIn("if (_htmlFilterKey(node.title).toLowerCase().indexOf(state.lower) === -1) return false;",
                      unpaged)
        self.assertIn('node.titleWithHighlight = _highlightInHtml(node.title, state.search);', unpaged)

    def test_the_highlights_and_the_match_count_are_kept(self):
        paged = self.apply[:self.apply.index('count = _applyPaginatedFilter(')]
        self.assertIn('_filterTerm = state.lower;', paged)
        self.assertIn('state.cols.forEach(function(f) { _filterColTerms[f.colIdx] = f.val; });', paged)
        self.assertIn("$('#' + CARD_CODE + '_matches').text(state.search ? '(' + count + ' matches)' : '');",
                      self.apply)

    def test_a_column_filter_with_no_value_is_no_filter(self):
        """A select can read null: the old handler's .val().trim() threw on one."""
        self.assertIn("var val = String($(this).val() || '').trim().toLowerCase();",
                      _function(self.script, '_columnFilters'))


# The slice of the shared script run in node: the composed filter and the selection restore,
# over plain rows, with what they ask of the page stubbed. The functions are cut from the
# script as the page carries it, so this runs the code the browser runs.
NODE_FUNCTIONS = (
    '_isMarkupColumn', '_htmlFilterKey', '_activeNodes', '_nodeMatchesGlobal', '_nodeMatchesColFilters',
    '_applyPaginatedFilter', '_clearPaginatedFilter', '_getNodeFieldValue', '_nodeMatchesJsFilters',
    '_hasActiveJsFilters', '_filterState', '_nodePassesFilters', '_applyFilters', '_staticKeys',
    '_restorePagedSelection', '_snapshotState', '_columnKey', '_restoreColumnFilters', '_dropUnofferedFacets',
)

NODE_HARNESS = r"""
const vm = require('vm');
const FUNCTIONS = %(functions)s;

const ROWS = [
    {key: 'r1', title: 'Butt hinge 100', data: {code: 'P-001', finish: 'Brass'}},
    {key: 'r2', title: 'Butt hinge 75', data: {code: 'P-002', finish: 'Chrome'}},
    {key: 'r3', title: 'Flush hinge 100', data: {code: 'P-003', finish: 'Chrome'}},
    {key: 'r4', title: 'Lever handle', data: {code: 'P-100', finish: 'Chrome'}},
    {key: 'r5', title: 'Screw 4 x 10', data: {code: 'P-005', finish: 'Zinc'}},
    {key: 'r6', title: 'Knob', data: {code: 'P-006', finish: 'Brass'},
     children: [{key: 'r6a', title: 'Knob rose', data: {code: 'P-061', finish: 'Brass'}}]},
];

function extend() {
    const args = Array.prototype.slice.call(arguments);
    const deep = typeof args[0] === 'boolean' ? args.shift() : false;
    const target = args.shift();
    args.forEach(function(src) {
        for (const k in src) {
            const v = src[k];
            target[k] = deep && v && typeof v === 'object' ? extend(true, {}, v) : v;
        }
    });
    return target;
}

// One grid: the closure's state and settings as globals of its own context, so the functions
// cut from the script read and write them as they do in the browser.
function grid(paged) {
    const ctx = {
        CARD_CODE: 'grid', PAGINATION: paged, CHECKBOX: true, DATA_MODE: 'static', NODE_COLUMN: 0,
        COLUMNS: [{field: 'title'}, {field: 'code'}, {field: 'finish'}],
        JS_FILTERS: [{field: 'finish'}], MARKUP_FIELDS: {}, STATIC_DATA: ROWS, FILTER_AUTO_EXPAND: true,
        _markupParser: null, _filterKeys: Object.create(null),
        _allNodes: ROWS, _filteredNodes: null, _pagedFilterTest: null, _filterTerm: '', _filterColTerms: {},
        _searchTerm: '', _jsFilterActive: {}, _pagedSelectedKeys: {}, _childSelectionCounts: {},
        _currentPage: 3, _pageSize: 2,
        // The page: the header's controls, the match count, the tree fancytree keeps.
        controls: [], matchesText: null, loaded: [], highlighted: [], filtered: null, cleared: 0,
        // The facet panel: the values each field's block has a checkbox for.
        offered: {},
        Object: Object, String: String, parseInt: parseInt,
    };
    ctx.updateInfo = function() {};
    ctx._loadPage = function(page) { ctx._currentPage = page; ctx.loaded.push(page); };
    ctx._highlightInHtml = function(html, term) { ctx.highlighted.push(term); return html; };
    ctx._columnFilters = function() {
        return ctx.controls.filter(c => c.value)
            .map(c => ({colIdx: c.colIdx, val: c.value.toLowerCase(), fixed: false}));
    };
    const tree = {
        filterNodes: function(test) {
            const matched = [];
            const walk = nodes => nodes.forEach(n => { if (test(n)) matched.push(n.key); walk(n.children || []); });
            walk(ROWS);
            ctx.filtered = matched;
            return matched.length;
        },
        clearFilter: function() { ctx.filtered = null; ctx.cleared++; },
    };
    const $ = function(what) {
        // A column filter: a text box, or a select when it has options.
        if (what && what.colIdx !== undefined) {
            return {
                val: v => v === undefined ? what.value : (what.value = v),
                data: () => what.colIdx,
                is: selector => selector === 'select' && Array.isArray(what.options),
                find: () => ({filter: fn => ({length: (what.options || []).filter(o => fn.call({value: o})).length})}),
            };
        }
        if (what && what.checkbox !== undefined) return {val: () => what.checkbox};
        if (String(what).endsWith('.treegrid-col-filter')) {
            return {each: fn => ctx.controls.forEach(c => fn.call(c))};
        }
        if (String(what).endsWith('_js_filter_panel')) {
            return {length: 1, find: function(selector) {
                const field = /data-field="([^"]*)"/.exec(selector)[1];
                return {each: fn => (ctx.offered[field] || []).forEach(v => fn.call({checkbox: v}))};
            }};
        }
        if (String(what).endsWith('_matches')) {
            return {text: t => { ctx.matchesText = t; }};
        }
        throw new Error('unexpected selector ' + what);
    };
    $.extend = extend;
    $.ui = {fancytree: {getTree: () => tree}};
    ctx.$ = $;
    vm.createContext(ctx);
    vm.runInContext(FUNCTIONS, ctx);
    return ctx;
}

function keys(nodes) { return nodes === null ? null : nodes.map(n => n.key); }

const out = {};

for (const paged of [true, false]) {
    const g = grid(paged);
    const shown = () => paged ? keys(g._filteredNodes) : g.filtered;
    const name = paged ? 'paged' : 'unpaged';
    g._jsFilterActive = {finish: {Brass: true}};
    g._applyFilters();
    out[name + '_facet'] = shown();
    g.controls = [{colIdx: 0, value: 'hinge'}, {colIdx: 1, value: ''}];
    g._applyFilters();
    out[name + '_facet_column'] = shown();
    g._searchTerm = '100';
    g._applyFilters();
    out[name + '_facet_column_search'] = shown();
    out[name + '_matches'] = g.matchesText;
    out[name + '_highlighted'] = g.highlighted.slice();
    if (paged) {
        out.paged_terms = [g._filterTerm, extend({}, g._filterColTerms)];
        // A reload puts the same filter over the rows it brings.
        out.paged_reload = keys(g._allNodes.filter(g._pagedFilterTest));
    }
    // The column filters cleared: the facet and the search stay in force.
    g.controls = [{colIdx: 0, value: ''}];
    g._applyFilters();
    out[name + '_facet_search'] = shown();
    // The search cleared too: the facet alone.
    g._searchTerm = '';
    g._applyFilters();
    out[name + '_facet_again'] = shown();
    out[name + '_matches_cleared'] = g.matchesText;
    // Nothing left.
    g._jsFilterActive = {finish: {}};
    g._applyFilters();
    out[name + '_none'] = shown();
    if (paged) out.paged_none_test = g._pagedFilterTest;
    else out.unpaged_cleared = g.cleared;
}

// What the snapshot takes, and that it is a copy.
{
    const g = grid(true);
    g._jsFilterActive = {finish: {Brass: true}};
    g.controls = [{colIdx: 0, value: 'Hinge'}, {colIdx: 2, value: ''}];
    g._searchTerm = '100';
    g._pagedSelectedKeys = {r2: true};
    g._childSelectionCounts = {r6: 1};
    const snap = g._snapshotState();
    g._jsFilterActive.finish.Zinc = true;
    g._pagedSelectedKeys.r3 = true;
    out.snapshot = snap;
}

// The column filters put back under the column each filtered, wherever it is now: a select's
// value only while the select offers it.
for (const offered of [false, true]) {
    const before = grid(true);
    before.controls = [{colIdx: 0, value: 'Hinge'}, {colIdx: 2, value: 'Chrome', options: ['', 'Brass', 'Chrome']}];
    const columns = before._snapshotState().columns;
    const after = grid(true);
    after.COLUMNS = [{field: 'finish'}, {field: 'code'}, {field: 'title'}];
    after.controls = [
        {colIdx: 0, value: '', options: offered ? ['', 'Brass', 'Chrome'] : ['', 'Brass']},
        {colIdx: 1, value: ''}, {colIdx: 2, value: ''},
    ];
    after._restoreColumnFilters(columns);
    out[offered ? 'columns_moved_offered' : 'columns_moved'] = after.controls.map(c => c.value);
}

// Two columns showing one field are told apart; a column with no field goes by its place.
{
    const g = grid(true);
    g.COLUMNS = [{field: 'title'}, {field: 'code'}, {title: 'No field'}, {field: 'code'}];
    out.column_keys = [0, 1, 2, 3, 9].map(i => g._columnKey(i));
}

// A hidden facet value no row holds now is let go; a lazy grid, whose rows are not all loaded, keeps it.
{
    const g = grid(true);
    g._jsFilterActive = {finish: {Zinc: true, Brass: true}};
    g.offered = {finish: ['Brass', 'Chrome']};
    g._dropUnofferedFacets();
    out.facets_kept = g._jsFilterActive;
    const lazy = grid(false);
    lazy.DATA_MODE = 'ajax';
    lazy._jsFilterActive = {finish: {Zinc: true}};
    lazy.offered = {finish: ['Brass']};
    lazy._dropUnofferedFacets();
    out.facets_lazy = lazy._jsFilterActive;
}

// The paged selection put back: keys the rows no longer hold go, unless the server sends the rows.
for (const mode of ['static', 'ajax']) {
    const g = grid(true);
    g.DATA_MODE = mode;
    g._restorePagedSelection({
        pagedSelected: {r2: true, r6a: true, gone: true}, childSelectionCounts: {r6: 1, gone: 2},
    });
    out['restore_' + mode] = [Object.keys(g._pagedSelectedKeys).sort(), Object.keys(g._childSelectionCounts).sort()];
}

process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which('node'), 'node is not on the path')
class TestTheComposedFilterInNode(TestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        script = _shared_script()
        functions = '\n'.join(_function(script, name) for name in NODE_FUNCTIONS)
        source = NODE_HARNESS % {'functions': json.dumps(functions)}
        handle, path = tempfile.mkstemp(suffix='.js')
        try:
            with os.fdopen(handle, 'w', encoding='utf-8') as file:
                file.write(source)
            run = subprocess.run([shutil.which('node'), path], capture_output=True, text=True, timeout=60)
        finally:
            os.remove(path)
        if run.returncode:
            raise AssertionError(f'node failed: {run.stderr}')
        cls.results = json.loads(run.stdout)

    def test_a_facet_alone(self):
        for mode in ('paged', 'unpaged'):
            with self.subTest(mode=mode):
                self.assertEqual(self.results[f'{mode}_facet'], ['r2', 'r3', 'r4', 'r5'])

    def test_a_column_filter_keeps_the_facet(self):
        for mode in ('paged', 'unpaged'):
            with self.subTest(mode=mode):
                self.assertEqual(self.results[f'{mode}_facet_column'], ['r2', 'r3'])

    def test_the_search_keeps_both(self):
        """The one hinge that is not brass and has 100 in it."""
        for mode in ('paged', 'unpaged'):
            with self.subTest(mode=mode):
                self.assertEqual(self.results[f'{mode}_facet_column_search'], ['r3'])
                self.assertEqual(self.results[f'{mode}_matches'], '(1 matches)')
        # Only fancytree's search marks the title; the paged grid's rows are marked as drawn.
        self.assertEqual(self.results['unpaged_highlighted'], ['100'])
        self.assertEqual(self.results['paged_highlighted'], [])
        self.assertEqual(self.results['paged_terms'], ['100', {'0': 'hinge'}])

    def test_a_paged_reload_reapplies_all_three(self):
        self.assertEqual(self.results['paged_reload'], ['r3'])

    def test_clearing_the_column_filters_leaves_the_facet_and_the_search(self):
        """The paged grid dropped both, its controls still showing them.

        A paged grid's search matches every value a row holds -- the handle's code is P-100 --
        and fancytree's the title alone. The brass hinge with 100 in its name stays hidden.
        """
        self.assertEqual(self.results['paged_facet_search'], ['r3', 'r4'])
        self.assertEqual(self.results['unpaged_facet_search'], ['r3'])

    def test_clearing_the_search_leaves_the_facet(self):
        for mode in ('paged', 'unpaged'):
            with self.subTest(mode=mode):
                self.assertEqual(self.results[f'{mode}_facet_again'], ['r2', 'r3', 'r4', 'r5'])
                self.assertEqual(self.results[f'{mode}_matches_cleared'], '')

    def test_with_nothing_left_the_filter_is_cleared(self):
        self.assertIsNone(self.results['paged_none'])
        self.assertIsNone(self.results['paged_none_test'])
        self.assertIsNone(self.results['unpaged_none'])
        self.assertEqual(self.results['unpaged_cleared'], 1)

    def test_the_snapshot_is_a_copy_of_every_piece(self):
        self.assertEqual(self.results['snapshot'], {
            'facets': {'finish': {'Brass': True}},
            'columns': {'field:title': 'Hinge'},
            'search': '100',
            'page': 3,
            'pagedSelected': {'r2': True},
            'childSelectionCounts': {'r6': 1},
        })

    def test_a_column_filter_goes_back_under_the_column_it_filtered(self):
        """The title column moved last: its filter follows it. The finish select now first offers no Chrome."""
        self.assertEqual(self.results['columns_moved'], ['', '', 'Hinge'])
        self.assertEqual(self.results['columns_moved_offered'], ['Chrome', '', 'Hinge'])

    def test_two_columns_of_one_field_keep_their_own_filters(self):
        self.assertEqual(
            self.results['column_keys'], ['field:title', 'field:code', 'index:2', 'field:code:1', 'index:9']
        )

    def test_a_hidden_facet_value_no_row_holds_is_let_go(self):
        self.assertEqual(self.results['facets_kept'], {'finish': {'Brass': True}})

    def test_a_lazy_grid_keeps_a_hidden_facet_value_its_loaded_rows_lack(self):
        self.assertEqual(self.results['facets_lazy'], {'finish': {'Zinc': True}})

    def test_a_restored_selection_drops_keys_the_grids_own_rows_no_longer_hold(self):
        """Rows' rows count: a child ticked on its own is kept."""
        self.assertEqual(self.results['restore_static'], [['r2', 'r6a'], ['r6']])

    def test_a_restored_selection_of_rows_the_server_sends_is_left_for_it_to_check(self):
        self.assertEqual(self.results['restore_ajax'], [['gone', 'r2', 'r6a'], ['gone', 'r6']])
