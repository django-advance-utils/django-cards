"""An empty many-to-many row with a ``placeholder`` draws its ``default`` muted, as an empty scalar row does.

``add_entry`` hands a related manager to ``_add_many_to_many_field`` and kept ``placeholder`` among its own
arguments, so the row the badges are drawn into never had it: with no badges it fell back to ``default``
unstyled, and a stand-in like 'Not set' read exactly like a value -- on the same card as scalar rows that were
muted. A relation with badges is drawn as before: the placeholder applies only where the default does.

Built under both packs, in the default layout (``_entry.html``) and the ``table`` layout (``table_body.html``),
which put ``entry_css_class`` in different places.
"""

from cards.standard import CardMixin
from django.test import RequestFactory, TestCase, override_settings
from django.views.generic import TemplateView

from cards_examples.models import Company, Sector

PACKS = ('bootstrap4', 'bootstrap5')
TEMPLATES = ('default', 'table')
MUTED = 'text-muted'


class _CardView(CardMixin, TemplateView):
    pass


class ManyToManyPlaceholderTests(TestCase):
    def setUp(self):
        self.company = Company.objects.create(name='Probe Ltd')

    def assert_everywhere(self, check, **entry):
        """Render the relation's row under each pack and layout, and check it inside that combination's
        ``subTest``, so a failure names where it is and the rest are still checked."""
        for pack in PACKS:
            for template_name in TEMPLATES:
                with self.subTest(pack=pack, template=template_name), override_settings(
                    DJANGO_CARDS_TEMPLATE_PACK=pack
                ):
                    view = _CardView()
                    view.request = RequestFactory().get('/')
                    card = view.add_card(card_name='probe', title='Probe', template_name=template_name)
                    card.add_entry(value=self.company.sectors, label='Sectors', **entry)
                    check(card.render())

    def test_an_empty_relation_draws_its_placeholder_muted(self):
        def check(html):
            self.assertIn('Not set', html)
            self.assertIn(MUTED, html)

        self.assert_everywhere(check, default='Not set', placeholder=True)

    def test_an_empty_relation_without_a_placeholder_is_drawn_as_before(self):
        def check(html):
            self.assertIn('Not set', html)
            self.assertNotIn(MUTED, html)

        self.assert_everywhere(check, default='Not set')

    def test_a_relation_with_badges_is_not_muted(self):
        self.company.sectors.add(Sector.objects.create(name='Retail'))

        def check(html):
            self.assertIn('Retail', html)
            self.assertNotIn('Not set', html)
            self.assertNotIn(MUTED, html)

        self.assert_everywhere(check, default='Not set', placeholder=True)
