"""A list or tree card draws only the latest pick's details.

Each pick posts for its entry's details, and the replies come back in whatever order the server
finishes them. The page opens on an entry and asks for its details once the document is ready, so
an entry picked before that reply arrives has two requests out at once. Drawn in arrival order, the
opening entry's reply could land second and fill the details card under the row just picked. Both
cards now post through ``window.cards_post_details`` (``standard/_details_request.html``), which
draws a reply only if nothing has been asked for since -- checked when the reply is drawn, since a
busy page holds a reply back after it has arrived.

The first classes pin where the cards post. The last runs the guard itself in node, when node is on
the path, with replies handed back in the order each case needs.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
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
        # The modal's own request carries the pick there; the guard does not check its replies.
        for pack in PACKS:
            with self.subTest(pack=pack):
                html = list_card_html(pack, ENTRIES, selected_id=1, modal=True)
                self.assertIn("django_modal.send_inputs({'button': 'details_html', 'entry_id': entry_id})", html)
                self.assertNotIn(DETAILS_POST, html)


def guard_script():
    html = render_to_string('cards/standard/_details_request.html')
    return re.search(r'<script>(.*)</script>', html, re.S).group(1)


class TestTheGuardScript(SimpleTestCase):

    def setUp(self):
        self.script = guard_script()

    def test_it_is_defined_once_per_page(self):
        self.assertIn(GUARD_DEFINED, self.script)

    def test_each_request_takes_the_next_number(self):
        self.assertIn('var latest = 0;', self.script)
        self.assertIn('var request = ++latest;', self.script)

    def test_a_reply_is_checked_when_it_is_drawn(self):
        draw = self.script.index('function draw() {')
        check = self.script.index('if (request !== latest', draw)
        busy = self.script.index('if (ajax_helpers.ajax_busy) {', draw)
        drawn = self.script.index('ajax_helpers.process_commands(response);', draw)
        self.assertLess(check, busy)
        self.assertLess(busy, drawn)
        self.assertIn('window.setTimeout(draw, busy_poll_ms());', self.script)
        self.assertEqual(self.script.count('ajax_helpers.process_commands('), 1)


# The guard run against a stand-in for ajax_helpers: post_json keeps each request's success, and the
# case hands the replies back in the order it needs. process_commands holds commands back while the
# page is busy, as both helpers do, records what it draws, and throws for a command called 'boom'.
NODE_HARNESS = r"""
'use strict';
const GUARD = %(guard)s;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function page(with_request_failed) {
    const env = {posts: [], drawn: [], failures: [], thrown: []};
    const win = {ajax_helpers_busy_poll_ms: 5, setTimeout: setTimeout};
    win.window = win;
    const helpers = {
        ajax_busy: false,
        window_location: '/list/1',
        post_json: (cfg) => env.posts.push(cfg),
        process_commands: function process(commands) {
            // As both helpers do: a busy page holds the commands back and looks again later.
            if (helpers.ajax_busy) {
                setTimeout(() => process(commands), win.ajax_helpers_busy_poll_ms);
                return;
            }
            for (const command of commands) {
                if (command.function === 'boom') {
                    throw new Error('boom');
                }
                env.drawn.push(command.entry);
            }
        },
    };
    if (with_request_failed) {
        helpers.request_failed = (response, reason, request) =>
            env.failures.push([reason, request.method, request.url, response && response.status]);
    }
    win.ajax_helpers = helpers;
    new Function('window', 'ajax_helpers', GUARD)(win, helpers);
    new Function('window', 'ajax_helpers', GUARD)(win, helpers);  // a second card on the page
    env.helpers = helpers;
    env.pick = (entry) => win.cards_post_details({'button': 'details_html', 'entry_id': entry});
    env.reply = (n, commands) => {
        const cfg = env.posts[n];
        try {
            cfg.success(commands || [{'function': 'html', 'entry': cfg.data.entry_id}], 'success', {status: 200});
        } catch (e) {
            env.thrown.push(e.message);
        }
    };
    return env;
}

async function main() {
    const out = {};
    let p;

    p = page(true);
    p.pick(1); p.pick(2); p.reply(1); p.reply(0);
    out.reversed = p.drawn;

    p = page(true);
    p.pick(1); p.reply(0); p.pick(2); p.reply(1);
    out.one_at_a_time = p.drawn;

    // The opening entry's reply lands while a modal is closing and waits; the page frees up, the
    // next entry is picked and its reply drawn before the first reply looks again.
    p = page(true);
    p.pick(1); p.helpers.ajax_busy = true; p.reply(0);
    p.helpers.ajax_busy = false; p.pick(2); p.reply(1);
    await sleep(30);
    out.held_then_superseded = p.drawn;

    p = page(true);
    p.pick(1); p.helpers.ajax_busy = true; p.reply(0);
    await sleep(15);
    out.held_while_busy = p.drawn.slice();
    p.helpers.ajax_busy = false;
    await sleep(15);
    out.held_then_drawn = p.drawn;

    p = page(true);
    p.pick(1); p.reply(0, [{'function': 'boom'}]);
    out.failing_with_request_failed = {failures: p.failures, thrown: p.thrown};

    p = page(false);
    p.pick(1); p.reply(0, [{'function': 'boom'}]);
    out.failing_without_request_failed = {failures: p.failures, thrown: p.thrown};

    // A page's own request_failed that throws: its error is logged, and the reply's is still thrown on.
    p = page(true);
    p.helpers.request_failed = () => { throw new Error('report broke'); };
    const logged = [];
    const console_error = console.error;
    console.error = (e) => logged.push(e.message);
    p.pick(1); p.reply(0, [{'function': 'boom'}]);
    console.error = console_error;
    out.failing_report = {logged: logged, thrown: p.thrown};

    p = page(true);
    p.pick(1); p.posts[0].success('not commands', 'success', {status: 200});
    out.not_commands = p.drawn;

    process.stdout.write(JSON.stringify(out));
}

main();
"""


@unittest.skipUnless(shutil.which('node'), 'node is not on the path')
class TestTheGuardInNode(SimpleTestCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        source = NODE_HARNESS % {'guard': json.dumps(guard_script())}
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

    def test_a_reply_that_lands_after_a_later_picks_is_dropped(self):
        self.assertEqual(self.results['reversed'], [2])

    def test_replies_in_turn_are_each_drawn(self):
        self.assertEqual(self.results['one_at_a_time'], [1, 2])

    def test_a_reply_held_by_a_busy_page_is_dropped_once_a_later_pick_is_drawn(self):
        self.assertEqual(self.results['held_then_superseded'], [2])

    def test_a_reply_held_by_a_busy_page_is_drawn_once_the_page_is_free(self):
        self.assertEqual(self.results['held_while_busy'], [])
        self.assertEqual(self.results['held_then_drawn'], [1])

    def test_a_reply_whose_commands_fail_is_reported_and_thrown_on(self):
        self.assertEqual(self.results['failing_with_request_failed'],
                         {'failures': [['commands', 'post', '/list/1', 200]], 'thrown': ['boom']})

    def test_a_request_failed_that_throws_does_not_hide_the_replys_error(self):
        self.assertEqual(self.results['failing_report'], {'logged': ['report broke'], 'thrown': ['boom']})

    def test_without_request_failed_it_is_only_thrown_on(self):
        self.assertEqual(self.results['failing_without_request_failed'], {'failures': [], 'thrown': ['boom']})

    def test_a_reply_that_is_not_commands_draws_nothing(self):
        self.assertEqual(self.results['not_commands'], [])
