"""Select All and the footer's count act on the rows a filter kept, not on the rows it hid.

Select All on a grid that is not paged called fancytree's selectAll(true), which visits every
node, so after a filter cut sixteen rows to five it ticked all sixteen, and a button acting on
the ticked rows acted on eleven the reader never saw. The paged grid's Select All did the same
from its list of every root key. The footer read "Showing 16 of 5 (filtered from 16)": it
asked fancytree for count(true), and fancytree's count() takes no argument.

Under a filter, Select All now ticks the rows it matched, each as a click on its own box would
(so a matched row takes its children with it, the grid's hierarchical rule), and the paged grid
ticks the roots its filter kept. Deselect All still clears every row, hidden ones included:
clearing can only take rows away from what a button acts on. The footer counts the matched rows
against every row, leaving out the "no matches" row fancytree adds.

This suite has no JavaScript engine, so the behaviour itself is checked in a browser against
the example page (cards_examples:treegrid_filtered_select). What is pinned here is that the
page carries both kinds of grid, and that the shared script keeps each fix where the handlers
reach it.
"""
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

    def _function(self, name):
        return _block(self._shared_script(), f'function {name}(tree) {{')

    def _click_handler(self, button):
        return _block(self._shared_script(), f"$('#' + CARD_CODE + '_{button}').on('click', function() {{")

    def test_both_grids_render_with_their_filters_and_select_buttons(self):
        html = self._render()
        for card, select_all in (('grouped_parts', 'select_all'), ('paged_parts', 'select_all_pages')):
            with self.subTest(card=card):
                self.assertIn(f'id="{card}_table"', html)
                self.assertIn(f'id="{card}_{select_all}"', html)
                self.assertIn(f'id="{card}_filter_input"', html)
        self.assertEqual(html.count('<tr class="treegrid-column-filters">'), 2)

    # Select All

    def test_select_all_goes_through_the_filter(self):
        """The handler no longer ticks every node itself."""
        handler = self._click_handler('select_all')
        self.assertIn('_selectAllShown(', handler)
        self.assertNotIn('selectAll(true)', handler)

    def test_under_a_filter_only_matched_rows_are_ticked(self):
        body = self._function('_selectAllShown')
        unfiltered, filtered = body.split('return;', 1)
        self.assertIn('if (!_filterIsActive(tree))', unfiltered)
        self.assertIn('tree.selectAll(true)', unfiltered)
        self.assertNotIn('selectAll', filtered)
        # Ticked one at a time, as a click would, so selectMode 3 handles a matched row's
        # children and parents; the "no matches" placeholder is never ticked.
        self.assertRegex(filtered, r'if \(node\.match && !node\.isStatusNode\(\)\) node\.setSelected\(true\)')

    def test_whether_a_filter_is_on_is_asked_of_fancytree(self):
        self.assertIn('tree.isFilterActive()', self._function('_filterIsActive'))

    def test_the_paged_select_all_takes_the_filtered_roots(self):
        handler = self._click_handler('select_all_pages')
        self.assertIn('_activeNodes().forEach', handler)
        self.assertNotIn('_allKeys', handler)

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
