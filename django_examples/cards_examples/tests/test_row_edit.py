"""``CardMixin.row_edit`` saves a cell edited in place: the ``{row: 'edit'}`` command.

The table, the column's index and the row's id all come from the page. ``row_edit`` used to read
the row by id from the table's model and save whichever column the index named, so a post could
change any column of any row of the model: one the table never shows, through a column the table
never made editable. Every column has ``alter_object``; only those in the table's ``edit_fields``
are drawn with an input.

Now a column outside ``edit_fields``, or an index outside the table's columns, is refused
(``PermissionDenied``), and a row the table's query does not give (its filters, or the view's
``get_<table_id>_query``), a malformed row id or a table the view does not build is not found
(``Http404``). Nothing is saved in either case.

The ``setup_table_<id>`` hook used to run a second time, adding every column again. It runs once,
and the row comes back as ``row_refresh`` sends it.
"""
import json

from ajax_helpers.mixins import AjaxHelpers
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.test import RequestFactory, TestCase
from django.views.generic import TemplateView

from cards.base import CARD_TYPE_DATATABLE
from cards.standard import CardMixin
from cards_examples.models import Company


class _TableView(AjaxHelpers, CardMixin, TemplateView):
    table_filter = None
    max_records = None

    def setup_datatable_cards(self):
        self.add_card(card_name='companies', group_type=CARD_TYPE_DATATABLE, datatable_model=Company)
        self.add_card(card_name='others', group_type=CARD_TYPE_DATATABLE, datatable_model=Company)

    def setup_table_companies(self, table, details_object):
        table.add_columns('id', 'name', 'number')
        table.edit_fields = ['name']
        if self.table_filter is not None:
            table.filter = self.table_filter
        if self.max_records is not None:
            table.max_records = self.max_records

    def setup_table_others(self, table, details_object):
        table.add_columns('id', 'name', 'number')


class _QueryView(_TableView):
    """Leaves out a company the table itself would show."""

    def get_companies_query(self, table, **kwargs):
        return table.get_query(**kwargs).exclude(name='Copper')


def _view(view_cls=_TableView, **attrs):
    view = view_cls()
    view.request = RequestFactory().post('/')
    for name, value in attrs.items():
        setattr(view, name, value)
    return view


def _edit(view, row, changed, value, table_id='companies'):
    """Posts the row as the page holds it, with the cell at ``changed`` set to ``value``."""
    row_data = [row.pk, row.name, row.number]
    if isinstance(changed, int) and 0 <= changed < len(row_data):
        row_data[changed] = value
    response = view.row_edit(table_id=table_id, row_no=f'i{row.pk}', changed=[changed],
                             row_data=json.dumps(row_data))
    return json.loads(response.content)


class TestRowEdit(TestCase):

    def setUp(self):
        self.brass = Company.objects.create(name='Brass', number='7', active=True)
        self.copper = Company.objects.create(name='Copper', number='8')

    def assertUnchanged(self, company, name, number):
        company.refresh_from_db()
        self.assertEqual((company.name, company.number), (name, number))

    def test_an_editable_column_is_saved(self):
        command, = _edit(_view(), self.brass, 1, 'Bronze')
        self.assertUnchanged(self.brass, 'Bronze', '7')
        self.assertEqual(command['function'], 'refresh_row')
        self.assertEqual(command['row_no'], f'i{self.brass.pk}')
        self.assertEqual(command['table_id'], 'companies')
        self.assertEqual(command['data'], [self.brass.pk, 'Bronze', '7'])

    def test_the_setup_hook_runs_once(self):
        """`setup_datatable_cards` already ran it; a second run would add every column again."""
        view = _view()
        command, = _edit(view, self.brass, 1, 'Bronze')
        self.assertEqual(len(view.tables['companies'].columns), 3)
        self.assertEqual(len(command['data']), 3)

    def test_a_column_the_table_did_not_make_editable_is_refused(self):
        with self.assertRaises(PermissionDenied):
            _edit(_view(), self.brass, 2, '99')
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_a_table_with_no_editable_columns_saves_nothing(self):
        with self.assertRaises(PermissionDenied):
            _edit(_view(), self.brass, 1, 'Bronze', table_id='others')
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_an_index_outside_the_columns_is_refused(self):
        for changed in (3, -1, -2, 'name', None):
            with self.subTest(changed=changed), self.assertRaises(PermissionDenied):
                _edit(_view(), self.brass, changed, 'Bronze')
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_no_changed_index_is_refused(self):
        view = _view()
        for changed in (None, []):
            with self.subTest(changed=changed), self.assertRaises(PermissionDenied):
                view.row_edit(table_id='companies', row_no=f'i{self.brass.pk}', changed=changed,
                              row_data=json.dumps([self.brass.pk, 'Bronze', '7']))
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_a_row_the_tables_filter_leaves_out_is_not_found(self):
        for table_filter in ({'active': True}, Q(active=True)):
            with self.subTest(table_filter=table_filter), self.assertRaises(Http404):
                _edit(_view(table_filter=table_filter), self.copper, 1, 'Bronze')
        self.assertUnchanged(self.copper, 'Copper', '8')

    def test_a_row_the_tables_filter_shows_is_saved(self):
        _edit(_view(table_filter=Q(active=True)), self.brass, 1, 'Bronze')
        self.assertUnchanged(self.brass, 'Bronze', '7')

    def test_a_row_the_views_query_leaves_out_is_not_found(self):
        with self.assertRaises(Http404):
            _edit(_view(_QueryView), self.copper, 1, 'Bronze')
        self.assertUnchanged(self.copper, 'Copper', '8')
        _edit(_view(_QueryView), self.brass, 1, 'Bronze')
        self.assertUnchanged(self.brass, 'Bronze', '7')

    def test_a_malformed_row_id_is_not_found(self):
        view = _view()
        row_data = json.dumps([self.brass.pk, 'Bronze', '7'])
        for row_no in (None, '', 'i', str(self.brass.pk), f'x{self.brass.pk}', f'i{self.brass.pk}a',
                       f'i-{self.brass.pk}', 'i٣', 'i' + '9' * 20, ['i1']):
            with self.subTest(row_no=row_no), self.assertRaises(Http404):
                view.row_edit(table_id='companies', row_no=row_no, changed=[1], row_data=row_data)
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_a_table_the_view_does_not_build_is_not_found(self):
        for table_id in ('missing', None):
            with self.subTest(table_id=table_id), self.assertRaises(Http404):
                _edit(_view(), self.brass, 1, 'Bronze', table_id=table_id)
        self.assertUnchanged(self.brass, 'Brass', '7')

    def test_a_row_past_the_tables_max_records_is_still_found(self):
        """`get_query` slices to `max_records`; the check reads with it off, and puts it back."""
        view = _view(max_records=1)
        command, = _edit(view, self.copper, 1, 'Bronze')
        self.assertUnchanged(self.copper, 'Bronze', '8')
        self.assertEqual(command['data'], [self.copper.pk, 'Bronze', '8'])
        self.assertEqual(view.tables['companies'].max_records, 1)

    def test_a_row_the_edit_takes_out_of_the_table_answers_null(self):
        command, = _edit(_view(table_filter=Q(name__startswith='B')), self.brass, 1, 'Copper')
        self.assertUnchanged(self.brass, 'Copper', '7')
        self.assertEqual(command['function'], 'null')
