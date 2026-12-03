"""A datatable card's pivot filter is as wide as its panel, and the table has the rest of the line.

With ``show_pivot_table`` the template draws the filter panel in a wrapper beside the card. The
pair used to be Bootstrap columns (a sixth and five sixths from ``xl`` up), so the filter's share
grew with the window while the panel in it did not: on a wide screen an empty strip opened between
the panel and the table, some 240px of one at 3440.

The wrapper is a float now, sized by the panel, and the card carries no column class: a ``.card``
is a flex box, which is never laid under a float, so it takes what is left of the line. Below
``sm`` nothing floats, and the filter has the line with the table under it, as before.

``pivot_filter_class`` and ``pivot_table_class`` still replace the defaults outright, for a caller
that lays the pair out itself.

Built through ``CardMixin`` as ``test_show_header_message_table`` builds its datatable card: the
rows arrive by ajax, so rendering queries nothing. Each pack has its own copy of the template.
"""
import re

from cards.base import CARD_TYPE_DATATABLE
from cards.standard import CardMixin
from cards_examples.models import Company
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.views.generic import TemplateView

#: Each pack's spelling of "float from sm up".
FILTER_FLOAT = {'bootstrap4': 'float-sm-left', 'bootstrap5': 'float-sm-start'}


class _CardView(CardMixin, TemplateView):
    def setup_table(self, table, details_object):
        table.ajax_data = True
        table.add_columns('id', 'name')
        table.add_js_filters('pivot', 'name', filter_title='Name')


def _render(**extra_card_context):
    view = _CardView()
    view.request = RequestFactory().get('/')
    card = view.add_card(card_name='probe', title='Probe', group_type=CARD_TYPE_DATATABLE, datatable_model=Company,
                         extra_card_context={'show_pivot_table': True, **extra_card_context})
    return card.render()


def _classes(html):
    """The filter wrapper's classes and the card's, in that order."""
    filter_wrapper = re.search(r'<div class="([^"]*)">\s*<div class="jms-card">', html)
    card = re.search(r'<div class="([^"]*)" id="probe_card"', html)
    return filter_wrapper.group(1).split(), card.group(1).split()


class TestDatatablePivotColumns(SimpleTestCase):
    def _for_each_pack(self, check):
        for pack, filter_float in FILTER_FLOAT.items():
            with override_settings(DJANGO_CARDS_TEMPLATE_PACK=pack), self.subTest(pack=pack):
                check(filter_float)

    def test_the_filter_floats_at_its_own_width(self):
        def check(filter_float):
            filter_classes, _ = _classes(_render())
            self.assertIn(filter_float, filter_classes)
            self.assertIn('mw-100', filter_classes)
            self.assertEqual([name for name in filter_classes if name.startswith('col')], [])
        self._for_each_pack(check)

    def test_the_card_is_given_no_column_and_no_float(self):
        def check(filter_float):
            _, card_classes = _classes(_render())
            self.assertEqual([name for name in card_classes if name.startswith(('col', 'float'))], [])
        self._for_each_pack(check)

    def test_a_caller_s_own_classes_replace_the_defaults(self):
        def check(filter_float):
            filter_classes, card_classes = _classes(
                _render(pivot_filter_class='own-filter', pivot_table_class='own-table'))
            self.assertEqual(filter_classes, ['own-filter'])
            self.assertIn('own-table', card_classes)
            self.assertNotIn(filter_float, filter_classes)
        self._for_each_pack(check)
