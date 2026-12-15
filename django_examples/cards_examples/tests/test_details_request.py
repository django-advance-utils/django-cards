"""A list or tree card draws only the latest pick's details.

Each pick posts for its entry's details, and the replies come back in whatever order the server
finishes them. The page opens on an entry and asks for its details once the document is ready, so
an entry picked before that reply arrives has two requests out at once. Drawn in arrival order, the
opening entry's reply could land second and fill the details card under the row just picked. Both
cards now post through ``window.cards_post_details`` (``standard/_details_request.html``), which
draws a reply only if nothing has been asked for since.

There is no JavaScript engine here, so these pin the script: where the cards post, and the check
that drops a superseded reply.
"""
from types import SimpleNamespace

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings

from cards.card_list import CardTree
from cards.card_list.main import CardList

PACKS = ('bootstrap4', 'bootstrap5')

DETAILS_POST = "window.cards_post_details({'button': 'details_html', 'entry_id': entry_id});"
EMPTY_POST = "window.cards_post_details({'button': 'empty_details_html'});"
GUARD_DEFINED = 'window.cards_post_details = window.cards_post_details ||'


def list_card_html(pack, entries, selected_id='', modal=False):
    with override_settings(DJANGO_CARDS_TEMPLATE_PACK=pack):
        view = CardList()
        view.request = RequestFactory().get('/')
        extra = {'modal': True} if modal else None
        return view.add_list_card(list_entries=entries, card_name='list', selected_id=selected_id,
                                  extra_card_context=extra).render()


def tree_card_html(pack):
    class _TreeView(CardTree):
        list_title = 'Tree'

        def get_tree_data(self, selected_id):
            return [{'id': 'a', 'parent': '#', 'text': 'A'}, {'id': 'b', 'parent': '#', 'text': 'B'}]

    with override_settings(DJANGO_CARDS_TEMPLATE_PACK=pack):
        view = _TreeView()
        view.request = RequestFactory().get('/')
        view.setup_cards()
        return view.cards['tree_card'].render()


ENTRIES = [SimpleNamespace(pk=1, name='One'), SimpleNamespace(pk=2, name='Two')]


class TestTheCardsPostThroughTheGuard(SimpleTestCase):

    def test_a_list_card_posts_a_pick_and_an_empty_list_through_it(self):
        for pack in PACKS:
            with self.subTest(pack=pack):
                html = list_card_html(pack, ENTRIES, selected_id=1)
                self.assertEqual(html.count(GUARD_DEFINED), 1)
                self.assertIn(DETAILS_POST, html)
                self.assertIn(EMPTY_POST, html)
                # The guard comes before the script that calls it, and the opening entry's request
                # still waits for the document.
                self.assertLess(html.index(GUARD_DEFINED), html.index(DETAILS_POST))
                self.assertIn("window.cards_on_ready(function () { load_details('1'); });", html)
                self.assertNotIn("ajax_helpers.post_json({'data': {'button': 'details_html'", html)
                self.assertNotIn("ajax_helpers.post_json({'data': {'button': 'empty_details_html'", html)

    def test_a_tree_card_posts_a_pick_through_it(self):
        for pack in PACKS:
            with self.subTest(pack=pack):
                html = tree_card_html(pack)
                self.assertEqual(html.count(GUARD_DEFINED), 1)
                self.assertIn(DETAILS_POST, html)
                self.assertLess(html.index(GUARD_DEFINED), html.index(DETAILS_POST))
                self.assertNotIn("ajax_helpers.post_json({'data': {'button': 'details_html'", html)

    def test_a_list_card_in_a_modal_still_sends_the_modal_its_inputs(self):
        # The modal posts synchronously, so it never has two requests out to race.
        for pack in PACKS:
            with self.subTest(pack=pack):
                html = list_card_html(pack, ENTRIES, selected_id=1, modal=True)
                self.assertIn("django_modal.send_inputs({'button': 'details_html', 'entry_id': entry_id})", html)
                self.assertNotIn(DETAILS_POST, html)


class TestTheGuard(SimpleTestCase):

    def setUp(self):
        self.script = render_to_string('cards/standard/_details_request.html')

    def test_it_is_defined_once_per_page(self):
        self.assertIn(GUARD_DEFINED, self.script)

    def test_each_request_takes_the_next_number(self):
        self.assertIn('var latest = 0;', self.script)
        self.assertIn('var request = ++latest;', self.script)

    def test_a_reply_is_drawn_only_while_its_request_is_the_latest(self):
        self.assertIn("'success': function (response) {", self.script)
        self.assertIn("if (request === latest && typeof (response) === 'object') {", self.script)
        self.assertIn('ajax_helpers.process_commands(response);', self.script)
        self.assertEqual(self.script.count('ajax_helpers.process_commands('), 1)
