"""A ``table`` card puts an entry's ``entry_css_class`` on its value cell, as the default layout puts it on the entry.

An entry's ``placeholder`` -- a muted, italic stand-in for an empty value -- works by adding its classes to
``entry_css_class``, and only the default layout's ``_entry.html`` printed that. A ``table`` card drew the stand-in's
text exactly as it draws a value, so 'Not set' and a real figure looked the same. Any other ``entry_css_class`` given to
a table entry was dropped the same way.

Each pack has its own ``table_body.html``, so the card is built under both.
"""

from cards.standard import CardMixin
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.views.generic import TemplateView

PACKS = ('bootstrap4', 'bootstrap5')


class _CardView(CardMixin, TemplateView):
    pass


def _table_card():
    view = _CardView()
    view.request = RequestFactory().get('/')
    return view.add_card(card_name='probe', title='Probe table', template_name='table')


class TableEntryCssClassTests(SimpleTestCase):
    def render_under_each_pack(self, **entry):
        for pack in PACKS:
            with self.subTest(pack=pack), override_settings(DJANGO_CARDS_TEMPLATE_PACK=pack):
                card = _table_card()
                card.add_entry(**entry)
                yield card.render()

    def test_a_placeholder_is_drawn_muted(self):
        for html in self.render_under_each_pack(value='', label='Width', default='Not set', placeholder=True):
            self.assertRegex(html, r'<td class="[^"]*\btext-muted\b[^"]*"[^>]*>\s*Not set')

    def test_an_entry_css_class_reaches_the_value_cell(self):
        for html in self.render_under_each_pack(value='12', label='Depth', entry_css_class='text-right'):
            self.assertRegex(html, r'<td class="[^"]*\btext-right\b[^"]*"[^>]*>\s*12')

    def test_a_value_without_one_is_drawn_as_before(self):
        for html in self.render_under_each_pack(value='12', label='Depth'):
            self.assertRegex(html, r'<td class="[^"]*"[^>]*>\s*12')
            self.assertNotIn('text-muted', html)
