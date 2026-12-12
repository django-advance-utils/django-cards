"""Select All and the footer's count act on the rows a filter kept, not on the rows it hid.

Select All on a grid that is not paged called fancytree's selectAll(true), which visits every
node, so after a filter cut sixteen rows to five it ticked all sixteen, and a button acting on
the ticked rows acted on eleven the reader never saw. The paged grid's Select All did the same
from its list of every root key. The footer read "Showing 16 of 5 (filtered from 16)": it
asked fancytree for count(true), and fancytree's count() takes no argument.

Under a filter, Select All now ticks the matched rows that have no rows loaded under them, and
lets the grid's hierarchical rule (selectMode 3) tick a group once all its rows are: ticking a
matched group itself would tick the rows the filter hid in it, and a facet matches every group
whose own value is blank. It ticks without events, which made it quadratic in the matched rows.
The paged grid ticks the roots its filter kept, and a reload puts that filter back over the rows
it brings. Deselect All still clears every row, hidden ones included: clearing can only take rows
away from what a button acts on. The footer counts the matched rows against every row, leaving
out the "no matches" row fancytree adds.

This suite has no JavaScript engine, so the behaviour itself is checked in a browser against
the example page (cards_examples:treegrid_filtered_select). What is pinned here is that the
page carries both kinds of grid, and that the shared script keeps each fix where the handlers
reach it.
"""
import re

from django.contrib.staticfiles import finders
from django.test import TestCase

from cards_examples.tests import FACTORY
from cards_examples.tests.test_treegrid import TreegridViewTestMixin
from cards_examples.views.treegrid import TreegridFilteredSelectExample


def _block(source, opener):
    """The text between the brace that ends opener and the brace that closes it."""
    start = source.index(opener) + len(opener)
    depth = 1
    for i in range(start, len(source)):
        if source[i] == '{':
            depth += 1
        elif source[i] == '}':
            depth -= 1
            if depth == 0:
                return source[start:i]
    raise AssertionError(f'{opener!r} is never closed')


class TestTreegridFilteredSelection(TreegridViewTestMixin, TestCase):
    view_class = TreegridFilteredSelectExample

    def _shared_script(self):
        """The behaviour every grid on the page shares, emitted once."""
        html = self._render()
        start = html.index(FACTORY)
        return html[start:html.index('</script>', start)]

    def _function(self, name, arg='tree'):
        return _block(self._shared_script(), f'function {name}({arg}) {{')

    def _click_handler(self, button):
        return _block(self._shared_script(), f"$('#' + CARD_CODE + '_{button}').on('click', function() {{")

    def test_both_grids_render_with_their_filters_and_select_buttons(self):
        html = self._render()
        for card, select_all in (('grouped_parts', 'select_all'), ('paged_parts', 'select_all_pages')):
            with self.subTest(card=card):
                self.assertIn(f'id="{card}_table"', html)
                self.assertIn(f'id="{card}_{select_all}"', html)
                self.assertIn(f'id="{card}_filter_input"', html)
                self.assertIn(f'id="{card}_js_filter_panel"', html)
        self.assertEqual(html.count('<tr class="treegrid-column-filters">'), 2)

    # Select All

    def test_select_all_goes_through_the_filter(self):
        """The handler no longer ticks every node itself."""
        handler = self._click_handler('select_all')
        self.assertIn('_selectAllShown(', handler)
        self.assertNotIn('selectAll(true)', handler)

    def test_under_a_filter_a_group_is_not_ticked_for_matching(self):
        """Ticking a group ticks every row in it, the rows the filter hid in it among them.

        So a matched row is ticked only when it has no rows loaded under it, and a group is left
        to selectMode 3, which ticks it once all its rows are. A facet matches every group whose
        own value is blank, and a search can match a group's own title.
        """
        body = self._function('_selectAllShown')
        self.assertIn('var filtered = _filterIsActive(tree);', body)
        self.assertNotIn('selectAll', body)
        filtered = body[body.index('if (!filtered) {'):]
        filtered = filtered[filtered.index('return;'):]
        # A row hidden with nothing matched under it is passed over, rows and all.
        self.assertIn("if (!node.match && !node.subMatchCount) return 'skip';", filtered)
        # isLoaded(): a lazy row not yet opened has rows the filter has not seen, which would all
        # come in ticked when it opens (the loadChildren handler ticks a ticked row's rows).
        self.assertIn('if (node.match && node.isLoaded() && !_hasLoadedRows(node)) '
                      'node.setSelected(true, {noEvents: true});', filtered)

    def test_status_rows_are_never_ticked(self):
        """Not "No data." on an empty grid (which enabled a needs_selection button), nor "Loading..."."""
        body = self._function('_selectAllShown')
        self.assertLess(body.index("if (node.isStatusNode()) return 'skip';"), body.index('setSelected'))
        self.assertIn('if (!children[i].isStatusNode()) return true;', self._function('_hasLoadedRows', 'node'))

    def test_the_paged_select_page_passes_over_status_rows(self):
        """A reload can leave a filtered page empty, and fancytree fills it with "No data."."""
        handler = self._click_handler('select_page')
        self.assertNotIn('selectAll(true)', handler)
        self.assertLess(handler.index("if (node.isStatusNode()) return 'skip';"), handler.index('setSelected'))
        # With events, which keep the ticks of the other pages.
        self.assertIn('node.setSelected(true);', handler)

    def test_a_status_row_is_never_counted_or_posted(self):
        """A ticked parent ticks its "Load error!" row with its rows; the key must go no further."""
        script = self._shared_script()
        keys = _block(script, 'function getSelectedKeys() {')
        self.assertIn('tree.getSelectedNodes().filter(function(n) { return !n.isStatusNode(); })', keys)
        self.assertIn('if (PAGINATION && CHECKBOX && !data.node.isStatusNode()) {', script)

    def test_rows_are_ticked_without_events(self):
        """An event per row ran the select handler, a walk of the whole tree, once per row."""
        body = self._function('_selectAllShown')
        calls = re.findall(r'setSelected\(([^)]*)\)', body)
        self.assertEqual(len(calls), 2)
        self.assertEqual(set(calls), {'true, {noEvents: true}'})
        # The button tells the count, the needs_selection buttons and the form field once, after.
        handler = self._click_handler('select_all')
        self.assertLess(handler.index('_selectAllShown('), handler.index('updateSelectCount();'))
        self.assertIn('if (FORM_FIELD) _writeFormField();', handler)

    def test_whether_a_filter_is_on_is_asked_of_fancytree(self):
        self.assertIn('tree.isFilterActive()', self._function('_filterIsActive'))

    def test_the_paged_select_all_takes_the_filtered_roots(self):
        handler = self._click_handler('select_all_pages')
        self.assertIn('_activeNodes().forEach', handler)
        self.assertNotIn('_allKeys', handler)

    def test_a_paged_reload_puts_the_filter_back(self):
        """Or the paged Select All would tick the rows the filter kept before it, deleted ones too."""
        script = self._shared_script()
        applied = _block(script, 'function _applyPaginatedFilter(test) {')
        self.assertIn('_pagedFilterTest = test;', applied)
        self.assertIn('_filteredNodes = _allNodes.filter(test);', applied)
        # Every paged filter hands over its test, not a list of rows it matched once.
        self.assertEqual(set(re.findall(r'_applyPaginatedFilter\((\w+)', script)), {'function', 'test'})
        loaded = _block(script, '}).done(function(resp) {')
        self.assertIn('if (_pagedFilterTest) _filteredNodes = _allNodes.filter(_pagedFilterTest);', loaded)
        self.assertIn('deferred.resolve(_activeNodes().slice(0, _pageSize));', loaded)
        self.assertIn('_pagedFilterTest = null;', _block(script, 'function _clearPaginatedFilter() {'))

    def test_deselect_all_still_clears_every_row(self):
        """The decision: hidden rows' ticks go too, in either kind of grid."""
        self.assertIn('selectAll(false)', self._click_handler('deselect_all'))
        self.assertIn('_pagedSelectedKeys = {};', self._click_handler('deselect_all_pages'))

    def test_the_vendored_fancytree_offers_isFilterActive(self):
        """The fix reads fancytree's own filter state; a fancytree without it would throw."""
        path = finders.find('cards/fancytree/jquery.fancytree-all-deps.min.js')
        with open(path, encoding='utf-8') as f:
            self.assertIn('isFilterActive=function(){return!!this.enableFilter}', f.read())

    # The footer

    def test_the_footer_no_longer_asks_fancytree_for_a_visible_count(self):
        """count(true) was every node: fancytree's count() takes no argument."""
        self.assertNotRegex(self._shared_script(), r'\.count\(true\)')

    def test_the_footer_counts_matched_rows_against_every_row(self):
        info = _block(self._shared_script(), 'function updateInfo() {')
        unpaged = info[info.index('_rowCounts(tree)'):]
        self.assertIn('if (_filterIsActive(tree))', unpaged)
        self.assertIn("'Showing ' + rows.matched + ' of ' + rows.matched + ' (filtered from ' + rows.total + ')'",
                      unpaged)
        self.assertIn("'Showing ' + rows.total + ' of ' + rows.total + ' entries'", unpaged)

    def test_rows_are_counted_without_the_no_matches_row(self):
        body = self._function('_rowCounts')
        self.assertIn('if (node.isStatusNode()) return;', body)
        self.assertIn('if (node.match) counts.matched++;', body)
        self.assertLess(body.index('isStatusNode'), body.index('counts.total++'))
