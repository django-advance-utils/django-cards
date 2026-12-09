"""A drag saves the order of rows a card shows: an ordered datatable card's ``{datatable: 'sort'}``,
and a reorderable card list's ``save_list_order`` button.

Both take ``[position, pk]`` pairs from the page. They used to write the order field of every pk
the post named, so a post could reorder any row of the model: one the table's filters, the view's
``get_<table_id>_query`` or the list's ``get_list_entries`` leave out. A pair naming such a row is
now skipped, and the rows shown are saved as before. A payload that cannot be read writes nothing.
"""
from ajax_helpers.mixins import AjaxHelpers
from django.db import connection
from django.db.models import Q
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.views.generic import TemplateView

from cards.base import CARD_TYPE_ORDERED_DATATABLE
from cards.card_list.main import CardList
from cards.standard import CardMixin
from cards_examples.models import Status


class _OrderedView(AjaxHelpers, CardMixin, TemplateView):
    table_filter = None

    def setup_datatable_cards(self):
        self.add_card('statuses', group_type=CARD_TYPE_ORDERED_DATATABLE, datatable_model=Status)

    def setup_table_statuses(self, table, details_object):
        table.add_columns('id', 'name')
        if self.table_filter is not None:
            table.filter = self.table_filter


class _QueryView(_OrderedView):
    """Leaves out a status the table itself would show."""

    def get_statuses_query(self, table, **kwargs):
        return table.get_query(**kwargs).exclude(name='Closed')


class _ListQueryView(_OrderedView):
    """Hands the page its rows as a list."""

    def get_statuses_query(self, table, **kwargs):
        return [row for row in table.get_query(**kwargs) if row['name'] != 'Closed']


class _TextIdListQueryView(_OrderedView):
    """Hands the page its rows as a list, each id as text."""

    def get_statuses_query(self, table, **kwargs):
        return [dict(row, id=str(row['id'])) for row in table.get_query(**kwargs) if row['name'] != 'Closed']


def _most_parameters(call):
    """The most parameters any one statement ``call`` makes sends to the database."""
    sizes = [0]

    def record(execute, sql, params, many, context):
        sizes.append(len(params or ()))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record):
        call()
    return max(sizes)


def _view(view_cls=_OrderedView, **attrs):
    view = view_cls()
    view.request = RequestFactory().post('/')
    view.kwargs = {}
    for name, value in attrs.items():
        setattr(view, name, value)
    return view


def _put_back(*statuses):
    """Each subtest drags from the starting order, not from where the one before left the rows: ``setUp`` runs once
    per test, not per subtest."""
    for order, status in enumerate(statuses, 1):
        Status.objects.filter(pk=status.pk).update(order=order)


class _StatusList(CardList):
    model = Status

    def get_list_entries(self):
        return Status.objects.exclude(name='Closed')


class TestOrderedCardSort(TestCase):

    def setUp(self):
        self.open, self.held, self.closed = (Status.objects.create(name=name, order=order)
                                             for name, order in (('Open', 1), ('Held', 2), ('Closed', 3)))

    def orders(self):
        return dict(Status.objects.values_list('name', 'order'))

    def test_a_drag_of_the_rows_the_table_shows_is_saved(self):
        _view().datatable_sort(table_id='statuses', sort=[[1, self.held.pk], [2, self.open.pk], [3, self.closed.pk]])
        self.assertEqual(self.orders(), {'Held': 1, 'Open': 2, 'Closed': 3})

    def test_a_row_the_tables_filter_leaves_out_is_not_written(self):
        for table_filter in ({'name__in': ['Open', 'Held']}, Q(name__in=['Open', 'Held'])):
            with self.subTest(table_filter=table_filter):
                _put_back(self.open, self.held, self.closed)
                _view(table_filter=table_filter).datatable_sort(
                    table_id='statuses', sort=[[9, self.closed.pk], [1, self.held.pk], [2, self.open.pk]])
                self.assertEqual(self.orders()['Closed'], 3)
                self.assertEqual((self.orders()['Held'], self.orders()['Open']), (1, 2))

    def test_a_row_the_views_query_leaves_out_is_not_written(self):
        for view_cls in (_QueryView, _ListQueryView):
            with self.subTest(view=view_cls.__name__):
                _put_back(self.open, self.held, self.closed)
                # The shown rows move, so every release of reorder saves them: one that skips a drag leaving the
                # rows in their order would otherwise pass this with nothing saved.
                _view(view_cls).datatable_sort(table_id='statuses',
                                               sort=[[9, self.closed.pk], [5, self.open.pk], [1, self.held.pk]])
                self.assertEqual(self.orders()['Closed'], 3)
                self.assertEqual(self.orders()['Open'], 5)

    def test_a_list_the_views_query_gives_is_searched_not_sent_back(self):
        """A drag through a hook that hands over a list sends only the posted pks to the database: one statement
        naming every row's key ran past the database's limit on parameters for a long list (SQLite's is 32,766)."""
        Status.objects.bulk_create(Status(name=f'More {n}', order=10 + n) for n in range(60))

        most = _most_parameters(lambda: _view(_ListQueryView).datatable_sort(
            table_id='statuses', sort=[[5, self.open.pk], [1, self.held.pk]]))

        self.assertEqual((self.orders()['Open'], self.orders()['Held']), (5, 1))
        self.assertLess(most, 60)

    def test_a_list_whose_ids_are_text_is_searched_by_the_pk_they_name(self):
        _view(_TextIdListQueryView).datatable_sort(
            table_id='statuses', sort=[[9, self.closed.pk], [5, self.open.pk], [1, self.held.pk]])
        self.assertEqual(self.orders(), {'Open': 5, 'Held': 1, 'Closed': 3})

    def test_a_payload_that_cannot_be_read_writes_nothing(self):
        for sort in (None, 'x', [[1]], [[1, 'not-a-pk']], [['first', self.open.pk]], [[-1, self.open.pk]],
                     [[-1, self.held.pk], [5, self.open.pk]], [[5, self.held.pk], ['first', self.open.pk]]):
            with self.subTest(sort=sort):
                _view().datatable_sort(table_id='statuses', sort=sort)
                self.assertEqual(self.orders(), {'Open': 1, 'Held': 2, 'Closed': 3})

    def test_a_table_the_view_does_not_build_is_not_found(self):
        for table_id in ('missing', None, ['statuses']):
            with self.subTest(table_id=table_id), self.assertRaises(Http404):
                _view().datatable_sort(table_id=table_id, sort=[[9, self.open.pk]])
        self.assertEqual(self.orders(), {'Open': 1, 'Held': 2, 'Closed': 3})


class TestCardListOrder(TestCase):

    def setUp(self):
        self.open, self.held, self.closed = (Status.objects.create(name=name, order=order)
                                             for name, order in (('Open', 1), ('Held', 2), ('Closed', 3)))

    def orders(self):
        return dict(Status.objects.values_list('name', 'order'))

    def save_order(self, sort):
        view = _StatusList()
        view.request = RequestFactory().post('/')
        return view.button_save_list_order(sort=sort)

    def test_a_drag_of_the_lists_entries_is_saved(self):
        self.save_order([[1, self.held.pk], [2, self.open.pk]])
        self.assertEqual(self.orders(), {'Held': 1, 'Open': 2, 'Closed': 3})

    def test_a_row_the_list_leaves_out_is_not_written(self):
        self.save_order([[0, self.closed.pk], [1, self.held.pk], [2, self.open.pk]])
        self.assertEqual(self.orders(), {'Held': 1, 'Open': 2, 'Closed': 3})

    def test_a_payload_that_cannot_be_read_writes_nothing(self):
        for sort in (None, [[1]], [[1, 'not-a-pk']]):
            with self.subTest(sort=sort):
                self.save_order(sort)
                self.assertEqual(self.orders(), {'Open': 1, 'Held': 2, 'Closed': 3})

    def test_a_list_of_entries_keeps_the_drag_to_them(self):
        """`get_list_entries` may give a list (or a sliced or combined queryset), which is searched
        by pk rather than narrowed."""
        for entries in (lambda: list(Status.objects.exclude(name='Closed')),
                        lambda: Status.objects.exclude(name='Closed').order_by('pk')[:5]):
            with self.subTest(entries=entries):
                _put_back(self.open, self.held, self.closed)
                view = _StatusList()
                view.request = RequestFactory().post('/')
                view.get_list_entries = entries
                view.button_save_list_order(sort=[[0, self.closed.pk], [5, self.open.pk], [1, self.held.pk]])
                self.assertEqual(self.orders()['Closed'], 3)
                self.assertEqual(self.orders()['Open'], 5)

    def test_a_bad_position_writes_nothing(self):
        # Each moves a row, as a drag does: a release of reorder that skips a drag leaving the rows in their order
        # would otherwise write nothing for these whether or not the positions are checked.
        for sort in ([[5, self.held.pk], [-1, self.open.pk]], [[5, self.held.pk], ['first', self.open.pk]],
                     [[None, self.open.pk]], [[-1, self.held.pk], [5, self.open.pk]]):
            with self.subTest(sort=sort):
                self.save_order(sort)
                self.assertEqual(self.orders(), {'Open': 1, 'Held': 2, 'Closed': 3})


class TestRowCommands(TestCase):

    def test_the_only_row_commands_are_the_row_handlers(self):
        """AjaxHelpers answers ``{row: '<name>'}`` with the view's ``row_<name>``, so no helper
        takes the prefix."""
        self.assertEqual({name for name in dir(CardMixin) if name.startswith('row_')},
                         {'row_edit', 'row_refresh', 'row_refresh_many'})
