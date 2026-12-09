from __future__ import annotations

import copy
import json

from ajax_helpers.utils import is_ajax
from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.http import Http404, HttpResponse, JsonResponse
from django.template.loader import render_to_string

from cards.base import CardBase, CARD_TYPE_HTML, CARD_TYPE_CARD_LAYOUT, CARD_TYPE_STANDARD, CARD_TYPE_CARD_MESSAGE, CARD_TYPE_LINKED_DATATABLES, CARD_TYPE_ACCORDION, CARD_TYPE_PANEL_LAYOUT, CARD_TYPE_IFRAME, CARD_TYPE_TREEGRID, CARD_TYPE_RAIL
# Re-exported so a view building tiles imports Tile from the same place as CardMixin.
from cards.base import Tile, BannerAction, BannerTile, CardSection, FeedItem, FEED_TONES, build_sections  # noqa: F401
from cards.base import check_section_ids, find_section, refuse_if_stacked, register_panel_layout, reset_section_stacks
from cards.panel_layout import PanelLayout, PanelSplit


class CardPostError(Exception):
    def __init__(self, value):
        self.value = value

    def __str__(self):
        return repr(self.value)

    def value(self):
        return self.value


def page_rows(table, request, results):
    """The rows ``results`` gives ``table``, as the page gets them.

    django-advanced-datatables 2.1.0 and later send the page ``get_page_array``: the same rows, with each cell's text
    escaped when the table escapes its cells (``DATATABLES_ESCAPE_CELLS``, or the table's ``escape_cells``), unless
    it is marked safe. An earlier release has only ``get_table_array``, and its rows reach the page as they always
    did.
    """
    page_array = getattr(table, 'get_page_array', None)
    return page_array(request, results) if page_array is not None else table.get_table_array(request, results)


def _derived_show_header(title, kwargs):
    """Whether a card that derives `show_header` rather than being told it should draw a header.

    `add_iframe_card` and `add_treegrid_card` take it off the title, and their templates draw the
    header only when there is something to put in it. A card given a menu but no title has
    something to put in it: the menu renders inside the header and nowhere else, so deriving from
    the title alone would drop it from the page without saying so.
    """
    return title is not None or kwargs.get('menu') is not None


class CardMixin:
    """
    CardMixin provides reusable support for managing, rendering, and interacting with cards within a Django view.

    This mixin enables views to define and organize visual card components, including:
      - Detail cards displaying field values from Django models
      - HTML content blocks or templates
      - Lists and layout cards with nested groups
      - Datatables (including sortable tables with drag-and-drop)

    It supports both HTMX-style and traditional rendering and can be extended alongside other mixins such as `AjaxHelpers`.

    Features:
    ---------
    - Declarative card setup via `add_card()`, `add_html_card()`, and `add_list_card()`
    - Grouping via `add_card_group()` and nested layouts via `add_layout_card()`
    - Dynamic rendering using `get_context_data()` and `render_card_groups()`
    - Server-side datatable support with automatic setup, sorting, and row editing
    - Delegated card rendering via a configurable `card_cls` (default: `CardBase`)

    Expected Usage:
    ---------------
    Views using this mixin typically implement `setup_cards()` and optionally `setup_datatable_cards()` to declare cards,
    and `cards_ready()` to adjust them once they all exist, before any is rendered.
    Cards can then be rendered into templates via `get_context_data()` or returned via AJAX responses.

    Example:
        class MyDetailView(CardMixin, DetailView):
            def setup_cards(self):
                self.add_card(title='Customer Info', details_object=self.object)
                self.add_html_card('custom_panel.html', {'customer': self.object})

    Requirements:
    -------------
    - The `card_cls` must implement a compatible interface (typically `CardBase`)
    - Works best in views where `self.request`, `self.object`, and `self.view` are available
    - Designed to integrate cleanly with `django-datatables`, `ajax-helpers`, and `django-menus`

    """
    card_cls: type[CardBase] = CardBase
    panel_layout_cls: type[PanelLayout] = PanelLayout

    def __init__(self, *args, **kwargs):
        self.tables = {}
        self.cards = {}
        self.card_groups = {}
        super().__init__(*args, **kwargs)

    def post(self, request, *args, **kwargs):
        if request.POST.get('datatable_data'):
            table_id = request.POST['table_id']

            field_setup_table_field = f'setup_table_{table_id}'
            if hasattr(self, field_setup_table_field):
                self.setup_datatable_cards()
                table = self.tables[table_id]
                linked_filter_field = request.POST.get('linked_filter_field')
                linked_filter_value = request.POST.get('linked_filter_value')
                field_query = f'get_{table_id}_query'
                if hasattr(self, field_query):
                    results = getattr(self, field_query)(table, **kwargs)
                elif linked_filter_field and linked_filter_value:
                    table.filter[linked_filter_field] = linked_filter_value
                    results = table.get_query(**kwargs)
                else:
                    results = table.get_query(**kwargs)
                table_data = table.get_json(request, results)
                return HttpResponse(table_data, content_type='application/json')
        # Treegrid self-dispatch: treegrid_data + card_id in JSON body
        if is_ajax(request) and request.content_type == 'application/json':
            try:
                body = json.loads(request.body)
            except (json.JSONDecodeError, ValueError):
                body = {}
            if body.get('treegrid_data'):
                card_id = body.get('card_id', '')
                parent_key = body.get('parent')
                extra = {k: v for k, v in body.items() if k not in ('treegrid_data', 'card_id', 'parent')}
                method_name = f'get_treegrid_{card_id}_data'
                if hasattr(self, method_name):
                    if extra:
                        data = getattr(self, method_name)(parent=parent_key, **extra)
                    else:
                        data = getattr(self, method_name)(parent=parent_key)
                    return JsonResponse(data, safe=False)
                return JsonResponse([], safe=False)
        # noinspection PyUnresolvedReferences
        if hasattr(super(), 'post'):
            # noinspection PyUnresolvedReferences
            return super().post(request, *args, **kwargs)
        elif is_ajax(request) and request.content_type == 'application/json':
            response = json.loads(request.body)
            raise CardPostError(f'May need to use AjaxHelpers Mixin or'
                                f' add one of these \n{", ".join(response.keys())}\nto ajax_commands ')

    def add_card_group(self, *args, div_css_class='', div_css='', div_id='', script='', group_title='', error_if_not_found=True, group_code='main'):
        """
        Groups multiple cards together under a specified `group_code`, with optional CSS styling.

        Each argument in `*args` can be:
          - A string referencing a key in `self.cards`, or
          - A card object returned from `add_card()` or similar.

        This allows logical grouping and layout of related cards, e.g., in columns or sections of a page.

        Args:
            *args: A variable number of card name strings or card objects to include in the group.
            div_css_class (str, optional): CSS class to apply to the container div of this group. Defaults to an empty string.
            div_css (str, optional): Inline CSS styles to apply to the container div. Defaults to an empty string.
            script (str, optional): JavaScript code to render in a ``<script>`` tag after the group div. Defaults to an empty string.
            error_if_not_found (bool, optional): If True, raises an error when a named card is not found in `self.cards`.
                                                 If False, missing cards are silently skipped. Defaults to True.
            group_code (str, optional): A string identifying which card group to append to (e.g., 'main', 'sidebar'). Defaults to 'main'.

        Side Effects:
            - Appends a dictionary to `self.card_groups[group_code]` containing:
                {
                    'div_css_class': div_css_class,
                    'div_css': div_css,
                    'cards': resolved_card_objects
                }

        Examples:
            self.add_card_group(
                'welcome', 'split', 'table_multiple_columns',
                'other', 'person', 'multi_fields_example', collapsed_card,
                div_css_class='col-6 float-left',
            )

            # Attach a script to a card group
            self.add_card_group(
                'timeline',
                script='$(function(){ $(".tl-evt").on("click", function(){ alert("clicked"); }); })',
            )
        """
        cards = []
        for card in args:
            if isinstance(card, str):
                if not (error_if_not_found or card in self.cards):
                    continue
                card = self.cards[card]
            refuse_if_stacked(self, card, 'a card group')
            cards.append(card)

        if group_code not in self.card_groups:
            self.card_groups[group_code] = []

        self.card_groups[group_code].append({'div_css_class': div_css_class,
                                             'div_css': div_css,
                                             'div_id': div_id,
                                             'script': script,
                                             'group_title': group_title,
                                             'cards': cards})

    def add_card(self,
                 card_name=None,
                 details_object=None,
                 title=None,
                 menu=None,
                 tab_menu=None,
                 sub_tab_menu=None,
                 scrollable_tab_menu=False,
                 template_name=None,
                 call_details_data=False,
                 group_type=CARD_TYPE_STANDARD,
                 show_created_modified_dates=False,
                 footer=None,
                 extra_card_context=None,
                 is_empty=False,
                 empty_template_name=None,
                 empty_message='N/A',
                 collapsed=None,
                 hidden_if_blank_or_none=None,
                 hidden_if_zero=None,
                 show_header=True,
                 header_icon=None,
                 header_css_class='',
                 ajax_reload=False,
                 reload_interval=None,
                 searchable=False,
                 exportable=False,
                 column_search=False,
                 border=None,
                 **kwargs) -> CardBase:
        """
        Creates and adds a detail card to the view, using the configured card class.

        This method instantiates a new card (typically a UI component representing an object’s details),
        optionally keyed by `card_name`, and adds it to the `self.cards` dictionary for later use in rendering.

        Args:
            card_name (str, optional): A unique identifier for the card. Used as a dictionary key in `self.cards`.
            details_object (object, optional): The object containing data to be displayed. Defaults to `self.object` if not provided.
            title (str, optional): Title text shown on the card.
            menu (list, optional): A list of menu actions associated with the card.
            tab_menu (list, optional): A list of tabbed menu items for the card.
            sub_tab_menu (list, optional): A second, quieter row of tabs under ``tab_menu``; left
                out when it has one visible tab or none.
            template_name (str, optional): The template path to use for rendering the card.
            call_details_data (bool, optional): Whether to invoke a method to populate additional card data. Defaults to False.
            group_type (str, optional): Type or layout category for the card. Defaults to CARD_TYPE_STANDARD.
            show_created_modified_dates (bool, optional): Whether to include created/modified timestamps. Defaults to False.
            footer (str, optional): Footer content to render at the bottom of the card.
            extra_card_context (dict, optional): Additional context to pass to the template rendering.
            is_empty (bool, optional): Whether the card should render as an "empty state". Defaults to False.
            empty_template_name (str, optional): Template to render when the card is empty.
            empty_message (str, optional): Message to show when no data is available. Defaults to 'N/A'.
            collapsed (bool, optional): If True, the card is initially collapsed.
            hidden_if_blank_or_none (list, optional): Field names to hide if blank or None.
            hidden_if_zero (list, optional): Field names to hide if value is zero.
            show_header (bool, optional): Whether to show the title / header of the card.
            border (str/bool, optional): Card chrome. ``None`` (default) keeps the Bootstrap
                card border. ``'thin'`` is a 1px hairline. ``'none'`` or ``False`` removes
                the border entirely — use with ``show_header=False`` for an icon-only card.
            **kwargs: Additional keyword arguments forwarded to the card constructor.

        Returns:
            object: The instantiated card object.

        Side Effects:
            - Stores the card in `self.cards` under `card_name` if `card_name` is provided.
        """

        request = getattr(self, 'request', None)

        if details_object is None:
            details_object = getattr(self, 'object', None)

        card = self.card_cls(request=request,
                             view=self,
                             details_object=details_object,
                             code=card_name,
                             title=title,
                             menu=menu,
                             tab_menu=tab_menu,
                             sub_tab_menu=sub_tab_menu,
                             scrollable_tab_menu=scrollable_tab_menu,
                             template_name=template_name,
                             call_details_data=call_details_data,
                             group_type=group_type,
                             show_created_modified_dates=show_created_modified_dates,
                             footer=footer,
                             extra_card_context=extra_card_context,
                             is_empty=is_empty,
                             empty_template_name=empty_template_name,
                             empty_message=empty_message,
                             collapsed=collapsed,
                             hidden_if_blank_or_none=hidden_if_blank_or_none,
                             hidden_if_zero=hidden_if_zero,
                             show_header=show_header,
                             header_icon=header_icon,
                             header_css_class=header_css_class,
                             ajax_reload=ajax_reload,
                             reload_interval=reload_interval,
                             searchable=searchable,
                             exportable=exportable,
                             column_search=column_search,
                             border=border,
                             **kwargs)

        if card_name is not None:
            self.cards[card_name] = card
        return card

    def add_layout_card(self, card_name=None) -> CardBase:
        """
        Creates and adds a layout card, which serves as a container for grouping and positioning child cards.

        A layout card allows other cards to be nested inside it using `add_child_card_group`, enabling flexible
        layout arrangements such as multi-column or grid-based designs.

        Args:
            card_name (str, optional): An optional identifier for the layout card. Used as a key in `self.cards` if provided.

        Returns:
            object: The instantiated layout card object, typically supporting `add_child_card_group()`.

        Example:
            layout_card = self.add_layout_card()

            layout_card.add_child_card_group(
                child_1_card,
                div_css_class='col-6 float-left',
                div_inner_css='border-style: solid;border-color: red',
                override_card_context={'item_css': 'color: blue'}
            )

            layout_card.add_child_card_group(
                child_2_card,
                div_css_class='col-6 float-left'
            )

            return layout_card
        """
        return self.add_card(card_name=card_name,
                             group_type=CARD_TYPE_CARD_LAYOUT)


    def add_panel_layout(self, card_name='panel_layout', layout_id=None,
                         direction=PanelSplit.HORIZONTAL,
                         resizable=True, full_height=True, min_height='400px',
                         css_class='', css_style='', persist=True, scroll_cards=False) -> PanelLayout:
        """
        Creates a CSS Grid-based panel layout with resizable and collapsible regions.

        Returns a PanelLayout object. Define the structure using its root split,
        then add cards to regions. Call layout.render() to get the card for use
        in add_card_group().

        Example:
            layout = self.add_panel_layout()
            root = layout.root

            sidebar = root.add_region('sidebar', size='250px', collapsible=True)
            right = root.add_split(direction='vertical')
            header = right.add_region('header', size='auto')
            main = right.add_region('main', size='1fr')

            sidebar.add_card(nav_card)
            main.add_card(content_card)

            self.add_card_group(layout.render(), div_css_class='col-12')

        Args:
            card_name (str, optional): Card name for the wrapper card. Defaults to 'panel_layout'.
            layout_id (str, optional): HTML id for the layout container. Defaults to
                ``panel_layout_<card_name>``. Must differ from ``card_name``, which the wrapper
                card takes as its id; the same name raises ``ValueError``.
            direction (str, optional): Root split direction - 'horizontal' or 'vertical'.
            resizable (bool, optional): Whether panels can be resized by dragging. Defaults to True.
            full_height (bool, optional): Whether to fill viewport height. Defaults to True.
            min_height (str, optional): CSS min-height when full_height is True. Defaults to '400px'.
            css_class (str, optional): Additional CSS classes for the layout container.
            css_style (str, optional): Additional inline styles for the layout container.
            scroll_cards (bool, optional): The lone card of a region or tab fills it and scrolls
                its own body, so a card longer than the window keeps its header and tab bar in
                view rather than the region scrolling them away. Several cards in a region keep
                the region's scroll, and a treegrid card scrolls its own grid. Off by default.

        Returns:
            PanelLayout: The layout object to configure and render.
        """
        layout = self.panel_layout_cls(
            view=self,
            card_name=card_name,
            layout_id=layout_id,
            direction=direction,
            resizable=resizable,
            full_height=full_height,
            min_height=min_height,
            css_class=css_class,
            css_style=css_style,
            persist=persist,
            scroll_cards=scroll_cards,
        )
        register_panel_layout(self, layout)
        return layout

    def add_list_card(self, list_entries, card_name=None, list_title='Entries',
                      selected_id='', list_menu=None, list_template_name='list_selection',
                      empty_list_message='No entries setup yet!',
                      extra_card_context=None) -> CardBase:
        """
        Creates and adds a list-style card to the view, useful for displaying selectable or informative lists.

        This method wraps a list of entries into a card using the specified template and context, and delegates
        rendering to `add_card`.

        Args:
           list_entries (iterable): The list of entries to display (e.g., objects, dicts, or strings).
           card_name (str, optional): A unique identifier for the card. Used as a dictionary key in `self.cards`.
           list_title (str, optional): The title displayed at the top of the list card. Defaults to 'Entries'.
           selected_id (str, optional): The identifier of the currently selected list entry, if applicable.
           list_menu (list, optional): A list of menu items or actions related to the list.
           list_template_name (str, optional): The name of the template used to render the list. Defaults to 'list_selection'.
           empty_list_message (str, optional): Message shown if `list_entries` is empty. Defaults to 'No entries setup yet!'.
           extra_card_context (dict, optional): Additional context variables passed to the template.

        Returns:
           object: The instantiated list-style card object.
"""

        context = {'list_title': list_title,
                   'entries': list_entries,
                   'selected_id': selected_id,
                   'empty_list_message': empty_list_message,
                   'details_button_action_name': 'details_html',
                   'details_empty_button_action_name': 'empty_details_html'}
        if extra_card_context is not None:
            context.update(extra_card_context)

        card = self.add_card(card_name=card_name,
                             title=list_title,
                             menu=list_menu,
                             group_type=CARD_TYPE_HTML,
                             template_name=list_template_name,
                             extra_card_context=context)
        return card

    def get_context_data(self, **kwargs):
        """
        Constructs the context data for rendering the view, including cards and card groups.

        Returns:
            dict: Context dictionary containing rendered cards and grouped card blocks.
        """
        self.build_cards()
        super_context = getattr(super(), 'get_context_data')
        if super_context and callable(super_context):
            context = super_context(**kwargs)
        else:
            context = {}
        context['cards'] = self.cards
        rendered_card_groups = {}
        for code, card_groups in self.card_groups.items():
            if len(card_groups) > 0:
                rendered_card_groups[code] = self.render_card_groups(card_groups)

        context['card_groups'] = rendered_card_groups
        return context

    def render_card_groups(self, card_groups):
        """
       Renders a collection of grouped cards into HTML using the default group template.

       Args:
           card_groups (list): List of card group dictionaries containing layout and card info.

       Returns:
           str: Rendered HTML string.
       """

        return render_to_string('cards/groups/groups.html', context={'groups': card_groups})

    def setup_cards(self):
        """
        Hook method for defining cards.

        Intended to be overridden in a subclass to add or configure cards for the view.
        Automatically called by `get_context_data()` before rendering cards.
        """
        if hasattr(super(), 'setup_cards'):
            super().setup_cards()

    def setup_datatable_cards(self):
        """
        Hook method for defining datatable-backed cards.

        Intended to be overridden in a subclass to setup any cards that use datatables.
        Automatically called before rendering or interacting with datatables.
        """
        if hasattr(super(), 'setup_datatable_cards'):
            super().setup_datatable_cards()

    def cards_ready(self):
        """
        Hook method called once every card exists, before any of them is rendered.

        Runs after `setup_datatable_cards()` and `setup_cards()` have returned -- each one's
        whole chain, every subclass override included -- from `build_cards()`, which is how
        every path that builds all the view's cards to render them builds them:
        `get_context_data()`, `button_reload_card()` and `button_accordion_load()`. Override it
        to adjust cards as a whole, such as a card a subclass builds only after its own
        `super().setup_cards()` call returns, which a `setup_cards()` override further up the
        chain never sees. Does nothing by default.

        It is not run by the paths that build only some of the cards, since there is no "every
        card" for it to see there: the datatable Ajax handlers (data, sort and row edit) run
        `setup_datatable_cards()` alone, and `CardList`'s detail handlers build only the detail
        cards. Configure a datatable's table in `setup_datatable_cards()` or `setup_table_<id>()`,
        and a detail card where it is built, so the rendered card and its Ajax data agree.
        """
        if hasattr(super(), 'cards_ready'):
            super().cards_ready()

    def build_cards(self):
        """
        Build every card the view has, then call `cards_ready()`.

        The one place the setup chain is spelled out, so that every path building all the cards
        to render them runs the hook. Call this, rather than the three steps, from any handler
        that builds the cards itself; `rebuild_cards()` first throws away the ones built so far.
        """
        # The section stacks are this build's: a second build starts them again.
        reset_section_stacks(self)
        self.setup_datatable_cards()
        self.setup_cards()
        self.cards_ready()

    def rebuild_cards(self):
        """
        Throw away the cards, card groups and tables built so far and build them all again.

        What an Ajax handler does to render one card on a view whose cards were not built for
        this request, or were built from state that has since changed.
        """
        self.cards = {}
        self.card_groups = {}
        self.tables = {}
        self.build_cards()

    def add_html_card(self, context_template_name, context=None, is_empty=False, **kwargs):
        """
        Renders a template into raw HTML and adds it as an HTML-style card to the view.

        This method uses Django's `render_to_string` to generate the card content from a template,
        then delegates card creation to `add_card` with `group_type=CARD_TYPE_HTML`.

        Args:
            context_template_name (str): The name or path of the template to render.
            context (dict, optional): Context data for rendering the template. If `details_object` is in `kwargs`,
                                      it is added to the context as `object`. The request is also added if available.
            is_empty (bool, optional): If True, no HTML is rendered and the card is treated as empty. Defaults to False.
            **kwargs: Additional keyword arguments passed to `add_card`, such as `card_name`, `title`, or `details_object`.

        Returns:
            object: The instantiated HTML-style card object.
        """
        if not is_empty:
            if context is None:
                context = {}
            if 'details_object' in kwargs:
                context['object'] = kwargs['details_object']
            request = getattr(self, 'request', None)
            if request is not None:
                context['request'] = request
            # Pass request= so render_to_string builds a RequestContext and runs
            # the context processors (notably csrf). Without it {% csrf_token %}
            # renders empty and any POST form inside an HTML card fails CSRF (403).
            html = render_to_string(context_template_name, context, request=request)
        else:
            html = ''

        return self.add_card(group_type=CARD_TYPE_HTML, html=html, is_empty=is_empty, **kwargs)

    def add_html_data_card(self, html, is_empty=False, **kwargs):
        """
        Adds a pre-rendered HTML block as an HTML-style card to the view.

        If `html` is a renderable object (e.g., a Django `TemplateResponse` or similar), it will be rendered into a string.
        If `is_empty` is True or `html` is None, an empty card will be rendered instead.

        Args:
            html (str or renderable, optional): The HTML content or an object with a `.render()` method.
            is_empty (bool, optional): If True, the card is considered empty and no HTML will be shown. Defaults to False.
            **kwargs: Additional keyword arguments passed to `add_card`, such as `card_name`, `title`, or `footer`.

        Returns:
            object: The instantiated HTML-style card object.
        """
        if not is_empty and html is not None:
            if not isinstance(html, str) and hasattr(html, 'render'):
                html = html.render()
        else:
            html = ''
        return self.add_card(group_type=CARD_TYPE_HTML, html=html, is_empty=is_empty, **kwargs)

    def add_message_card(self, card_name=None, title=None, message='', **kwargs):
        """
        Adds a message / warning card
        """
        card = self.add_card(
            card_name=card_name,
            group_type=CARD_TYPE_CARD_MESSAGE,
            title=title,
            extra_card_context={'message': message},
            **kwargs
        )
        return card

    def add_linked_datatables_card(self, card_name=None, title='Linked Datatables', datatables=None, **kwargs):
        """
        Adds a card containing multiple datatables displayed side by side.

        Clicking a row in one datatable filters the next datatable in the chain.
        Each datatable config is a dict with:
            - id (str): Unique table identifier, used as the table_id and to find setup_table_<id> methods.
            - model (Model): The Django model for this datatable.
            - title (str, optional): Display title above this datatable.
            - linked_field (str, optional): The model field to filter on when a row is selected in the previous table.
            - css_class (str, optional): Extra CSS class for the datatable's column div.

        Example:
            self.add_linked_datatables_card(
                card_name='drilldown',
                title='Company Drilldown',
                datatables=[
                    {'id': 'categories', 'model': CompanyCategory, 'title': 'Categories'},
                    {'id': 'companies', 'model': Company, 'title': 'Companies',
                     'linked_field': 'company_category_id'},
                    {'id': 'people', 'model': Person, 'title': 'People',
                     'linked_field': 'company_id'},
                ]
            )
        """
        if datatables is None:
            datatables = []
        return self.add_card(
            card_name=card_name,
            title=title,
            group_type=CARD_TYPE_LINKED_DATATABLES,
            datatables=datatables,
            **kwargs
        )

    def add_accordion_card(self, card_name=None, title=None, panels=None, multi_open=False,
                           full_height=False, min_height='300px', **kwargs):
        """
        Adds an accordion card containing multiple collapsible panels.

        Each panel can contain any type of card content. Panels can optionally
        load their content via AJAX when first expanded.

        Args:
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. If None, no card header is shown
                unless `show_header` says otherwise.
            panels (list): List of panel config dicts, each with:
                - card (CardBase): A card instance to render as the panel body.
                - title (str): Panel header text.
                - id (str, optional): Unique panel identifier.
                - expanded (bool, optional): Whether panel starts expanded. First panel defaults to True.
                - icon (str, optional): Font Awesome icon class for the panel header.
                - header_css_class (str, optional): Extra CSS class for the panel header.
                - ajax_load (bool, optional): If True, panel content loads via AJAX on first expand.
            multi_open (bool): If True, multiple panels can be open at once. Default False.
            full_height (bool): If True, accordion fills remaining viewport height. Default False.
            min_height (str): Minimum height CSS value when full_height is True. Default '300px'.

        Example:
            detail_card = self.add_card(title='Details')
            detail_card.add_rows('name', 'email')

            table_card = self.add_card(
                card_name='items_table',
                group_type=CARD_TYPE_DATATABLE,
                datatable_model=Item
            )

            self.add_accordion_card(
                card_name='my_accordion',
                title='Info',
                panels=[
                    {'title': 'Details', 'card': detail_card, 'icon': 'fas fa-info-circle'},
                    {'title': 'Items', 'card': table_card, 'expanded': False},
                    {'title': 'Lazy Panel', 'ajax_load': True, 'expanded': False},
                ]
            )
        """
        if panels is None:
            panels = []
        # Derived from the title alone, unlike the iframe and treegrid cards: the accordion
        # template draws its header on `show_header` by itself, so a menu is not a reason for one.
        show_header = kwargs.pop('show_header', title is not None)
        return self.add_card(
            card_name=card_name,
            title=title,
            group_type=CARD_TYPE_ACCORDION,
            panels=panels,
            multi_open=multi_open,
            full_height=full_height,
            min_height=min_height,
            show_header=show_header,
            **kwargs
        )

    def add_rail_card(self, card_name=None, title=None, panels=None, height='100%', pane_titles=True, **kwargs):
        """
        Adds a rail card: a column of icons down its left side, the open panel beside them.

        Each icon opens its panel -- one at a time, one always open. A panel that holds
        ``panels`` of its own opens a second column of icons beside the first rather than a
        pane, and that column's icons open their panels (or further columns) in turn. A panel takes
        the accordion's ``title``, ``icon``, ``card`` and ``expanded``, so an accordion's list of those
        moves across unchanged; its ``id``, ``ajax_load`` and ``header_css_class`` are not read here.

        The card is a card like any other, so it goes wherever a card goes: a panel region or
        tab, an accordion panel, a card group. The open pane scrolls on its own and the icon
        columns stay put.

        Showing a pane raises ``shown.cards.rail`` on it (native and jQuery, bubbling, with the
        pane's own button id as ``detail.button``), so a page can load a pane's content the first
        time it is opened -- the pane open when the page loads raises nothing, so load that one
        from the page's ready handler, as with an accordion's open panel. A rail inside the pane
        raises it for its own open pane too, and the event bubbles, so a listener on an outer
        pane sees its inner rail's: check ``event.target`` is the pane meant. Which panel is open
        lives in the page, so a reload of the card over ajax opens the server's choice again.

        Args:
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. If None, no card header is shown
                unless ``show_header`` says otherwise.
            panels (list): Panel dicts, each with:
                - title (str): the panel's name -- its icon's tooltip and its pane's title.
                - icon (str, optional): Font Awesome class for its icon. Without one the icon
                  is the title's first letter.
                - card (CardBase, optional): the card shown in its pane.
                - panels (list, optional): instead of a card, the panels of a column of icons
                  opened beside this one.
                - expanded (bool, optional): the panel open in its column. A column always has
                  one open: the first marked ``expanded``, or its first panel if none is -- so a
                  list with every panel closed, or several open, opens one here.
            height (str): The card's CSS height. ``'100%'``, the default, fills a panel region or
                tab, and alone in a ``scroll_cards`` region it fills that; where the card's
                container has no height of its own -- an accordion panel, a page -- give a length
                (``'480px'``), or the card is as tall as its tallest part. A length is kept in a
                ``scroll_cards`` region too.
            pane_titles (bool): Head each pane with its icon and title. Default True.

        Example::

            self.add_rail_card(card_name='tools', panels=[
                {'title': 'Sizes', 'icon': 'fas fa-ruler-combined', 'card': sizes_card},
                {'title': 'Messages', 'icon': 'fas fa-comment-alt', 'card': messages_card},
                {'title': 'Drawings', 'icon': 'fas fa-cut', 'panels': [
                    {'title': 'Cross sections', 'icon': 'fas fa-cut', 'card': sections_card},
                    {'title': 'Elevations', 'icon': 'fas fa-drafting-compass', 'card': elevations_card},
                ]},
            ])
        """
        if kwargs.get('collapsed') is not None:
            raise ValueError('A rail card does not fold: it has no collapse markup, and folded it could '
                             'not fill a region. Put it in a collapsible region or an accordion panel instead.')
        show_header = kwargs.pop('show_header', title is not None)
        return self.add_card(
            card_name=card_name,
            title=title,
            group_type=CARD_TYPE_RAIL,
            panels=panels or [],
            height=height,
            pane_titles=pane_titles,
            show_header=show_header,
            **kwargs
        )

    def add_iframe_card(self, card_name=None, title=None, iframe_url='', iframe_srcdoc='',
                        iframe_height='400px', iframe_sandbox='allow-scripts allow-same-origin',
                        **kwargs):
        """
        Adds an iframe card that embeds external content or inline HTML in a sandboxed iframe.

        Use `iframe_url` to load a URL, or `iframe_srcdoc` to provide inline HTML content
        (e.g. a Three.js scene, a chart, or any self-contained HTML page).

        Args:
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. If None, no header is shown, unless the
                card has a menu to put in one or `show_header` says otherwise.
            iframe_url (str, optional): URL to load in the iframe.
            iframe_srcdoc (str, optional): Inline HTML content for the iframe.
            iframe_height (str, optional): CSS height of the iframe. Defaults to '400px'.
                Use '100%' when inside a panel layout region for full-height.
            iframe_sandbox (str, optional): Sandbox attribute value. Defaults to
                'allow-scripts allow-same-origin'.
            **kwargs: Additional keyword arguments passed to `add_card`.

        Returns:
            object: The card object.

        Example:
            # Load an external URL
            self.add_iframe_card(
                card_name='docs',
                title='Documentation',
                iframe_url='https://docs.djangoproject.com/',
            )

            # Inline HTML (e.g. Three.js, D3, etc.)
            self.add_iframe_card(
                card_name='scene',
                title='3D Viewer',
                iframe_srcdoc='<html><body><h1>Hello</h1></body></html>',
                iframe_height='500px',
            )
        """
        show_header = kwargs.pop('show_header', _derived_show_header(title, kwargs))
        return self.add_card(
            card_name=card_name,
            title=title,
            group_type=CARD_TYPE_IFRAME,
            iframe_url=iframe_url,
            iframe_srcdoc=iframe_srcdoc,
            iframe_height=iframe_height,
            iframe_sandbox=iframe_sandbox,
            show_header=show_header,
            **kwargs,
        )

    def add_treegrid_card(self, card_name=None, title=None, treegrid_data_url='',
                          treegrid_columns=None, treegrid_read_only=True,
                          treegrid_height='600px', treegrid_indentation=20,
                          treegrid_icon_map=None, treegrid_show_filter=True,
                          treegrid_show_search=None, treegrid_show_expand_buttons=None,
                          treegrid_auto_hide_expand_buttons=False,
                          treegrid_expand_all=False, treegrid_show_column_filters=False,
                          treegrid_toolbar=None, treegrid_toolbar_after=None,
                          treegrid_toolbar_end=None,
                          treegrid_submit_label='Submit Selected',
                          treegrid_header_rows=None,
                          treegrid_node_column=0, treegrid_save_mode='auto',
                          treegrid_data_mode='ajax', treegrid_static_data=None,
                          treegrid_checkbox=False, treegrid_checkbox_column=0,
                          treegrid_show_select_buttons=True,
                          treegrid_show_submit_button=True,
                          treegrid_show_select_count=True,
                          treegrid_context_menu=None, treegrid_resizable=False,
                          treegrid_pagination=False, treegrid_page_size=50,
                          treegrid_filter_auto_expand=False,
                          treegrid_sortable=False,
                          treegrid_form_field='',
                          treegrid_row_click='',
                          treegrid_default_selected=None,
                          treegrid_borderless: bool = False,
                          treegrid_drag_drop: bool = False,
                          treegrid_drag_cross_level: bool = False,
                          treegrid_nowrap: bool = False,
                          treegrid_current_node: str = '',
                          treegrid_min_width: str = None,
                          treegrid_hover: str = None,
                          **kwargs) -> CardBase:
        """
        Adds a treegrid card using Fancytree for hierarchical data display.

        The treegrid renders a tree table with lazy-loaded children, optional inline
        editing, filtering, and expand/collapse controls.

        Args:
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. If None, no header is shown, unless the
                card has a menu to put in one or `show_header` says otherwise.
            treegrid_data_url (str): URL that returns JSON tree data. Must support
                a `parent` query parameter for lazy loading child nodes.
            treegrid_columns (list): Column definitions. Each is a dict with:
                - 'title' (str): Column header text.
                - 'field' (str): Data field name (from node.data).
                - 'width' (str, optional): CSS width.
                - 'editable' (bool, optional): Whether this column is editable.
                - 'css_class' (str, optional): Classes added to every cell in the column and
                  to its header, so an alignment set once lines the two up (e.g. 'text-center').
                - 'header_css_class' (str, optional): Classes for the header only. Overrides
                  'css_class' on the header when both are given.
            treegrid_read_only (bool): If True, disables inline editing. Defaults to True.
            treegrid_height (str): CSS max-height for the scrollable area. Defaults to '600px'.
            treegrid_indentation (int): Pixels of indentation per tree level. Defaults to 20.
            treegrid_icon_map (dict, optional): Maps node data 'type' values to FontAwesome
                classes, e.g. {'company': 'fas fa-building', 'person': 'fas fa-user'}.
            treegrid_show_filter (bool): If True, shows the search box and the Expand All /
                Collapse All buttons. Defaults to True.
            treegrid_show_search (bool, optional): Shows the search box on its own. Defaults to
                treegrid_show_filter.
            treegrid_show_expand_buttons (bool, optional): Shows Expand All / Collapse All on
                their own. Defaults to treegrid_show_filter.
            treegrid_auto_hide_expand_buttons (bool): If True, Expand All / Collapse All are
                hidden while nothing in the tree can expand (a flat list). Defaults to False.
            treegrid_expand_all (bool): If True, expands all nodes on initial load. Defaults to False.
            treegrid_show_column_filters (bool): If True, shows a per-column filter row below headers.
            treegrid_toolbar (list, optional): Custom toolbar buttons. Each is a dict with:
                - 'label' (str): Button text.
                - 'icon' (str, optional): FontAwesome class (e.g. 'fas fa-plus').
                - 'name' (str): Identifier posted back as button_{card_name}_{name}.
                - 'button_class' (str, optional): Classes replacing 'btn-outline-secondary'.
                - 'needs_selection' (int|bool, optional): Renders the button disabled until
                  that many rows are ticked (True means 1). Needs treegrid_checkbox.
            treegrid_toolbar_after (list, optional): Buttons rendered after the selection
                buttons, in the same format as treegrid_toolbar.
            treegrid_toolbar_end (list, optional): Buttons rendered at the end of the toolbar,
                after the card's own Expand All / Collapse All, in the same format as
                treegrid_toolbar.
            treegrid_show_select_buttons (bool): If False, leaves out the Select All /
                Deselect All buttons a checkbox grid renders. Defaults to True.
            treegrid_show_submit_button (bool): If False, leaves out the submit button a
                checkbox grid renders (see treegrid_submit_label). Defaults to True.
            treegrid_show_select_count (bool): If False, leaves out the "N selected" counter a
                checkbox grid renders. Defaults to True.
            treegrid_current_node (str, optional): Expands STATIC DATA ONLY to show the node key specified.
            treegrid_drag_drop (bool): Allows dragging and dropping nodes. Defaults to False. CANNOT BE USED WITH STATIC DATA.,
            treegrid_drag_cross_level (bool): Used with treegrid_drag_drop to allow multi-level drag and drop. Defaults to False,
            treegrid_nowrap (bool): If the cells of treegrid should not wrap text. Defaults to False,
            treegrid_min_width (str): Minimum width for the treegrid table. Left as None it is
                600px, or 100% for a treegrid placed in a panel layout region or tab, which can be
                dragged narrower than 600px. '' sets no floor at all.
            treegrid_hover (str): 'cell' lights the cell under the pointer, the cue for a grid
                edited in place; 'row' lights the whole row, for one read a row at a time (an
                editable cell in it keeps the cell cue too). Left as None it is the project's
                DJANGO_CARDS_TREEGRID_HOVER setting, or 'cell' without one.
            **kwargs: Additional keyword arguments passed to `add_card`.

        Returns:
            object: The card object.

        Example:
            self.add_treegrid_card(
                card_name='org_tree',
                title='Organisation',
                treegrid_data_url=reverse('org_tree_data'),
                treegrid_columns=[
                    {'title': 'Name', 'field': 'title', 'width': '40%'},
                    {'title': 'Role', 'field': 'role', 'width': '30%', 'editable': True},
                    {'title': 'Email', 'field': 'email', 'width': '30%'},
                ],
                treegrid_read_only=False,
                treegrid_icon_map={
                    'department': 'fas fa-building',
                    'person': 'fas fa-user',
                },
            )
        """
        static_data = copy.deepcopy(treegrid_static_data) if treegrid_static_data else None
        if treegrid_columns is None:
            treegrid_columns = []
        if treegrid_icon_map is None:
            treegrid_icon_map = {}
        if treegrid_current_node and static_data:
            self._mark_current_node_ancestors(static_data, treegrid_current_node)
        show_header = kwargs.pop('show_header', _derived_show_header(title, kwargs))
        return self.add_card(
            card_name=card_name,
            title=title,
            group_type=CARD_TYPE_TREEGRID,
            treegrid_data_url=treegrid_data_url,
            treegrid_columns=treegrid_columns,
            treegrid_read_only=treegrid_read_only,
            treegrid_height=treegrid_height,
            treegrid_indentation=treegrid_indentation,
            treegrid_icon_map=treegrid_icon_map,
            treegrid_show_filter=treegrid_show_filter,
            treegrid_show_search=treegrid_show_search,
            treegrid_show_expand_buttons=treegrid_show_expand_buttons,
            treegrid_auto_hide_expand_buttons=treegrid_auto_hide_expand_buttons,
            treegrid_expand_all=treegrid_expand_all,
            treegrid_show_column_filters=treegrid_show_column_filters,
            treegrid_toolbar=treegrid_toolbar or [],
            treegrid_toolbar_after=treegrid_toolbar_after or [],
            treegrid_toolbar_end=treegrid_toolbar_end or [],
            treegrid_submit_label=treegrid_submit_label,
            treegrid_header_rows=treegrid_header_rows or [],
            treegrid_node_column=treegrid_node_column,
            treegrid_save_mode=treegrid_save_mode,
            treegrid_data_mode=self._resolve_treegrid_data_mode(
                treegrid_data_mode, treegrid_data_url, static_data),
            treegrid_static_data=static_data or [],
            treegrid_checkbox=treegrid_checkbox,
            treegrid_checkbox_column=treegrid_checkbox_column,
            treegrid_show_select_buttons=treegrid_show_select_buttons,
            treegrid_show_submit_button=treegrid_show_submit_button,
            treegrid_show_select_count=treegrid_show_select_count,
            treegrid_context_menu=treegrid_context_menu or [],
            treegrid_context_menu_html=self._build_context_menu_html(
                treegrid_context_menu, card_name),
            treegrid_resizable=treegrid_resizable,
            treegrid_pagination=treegrid_pagination,
            treegrid_page_size=treegrid_page_size,
            treegrid_filter_auto_expand=treegrid_filter_auto_expand,
            treegrid_sortable=treegrid_sortable,
            treegrid_form_field=treegrid_form_field,
            treegrid_row_click=treegrid_row_click,
            treegrid_default_selected=treegrid_default_selected or [],
            treegrid_borderless=treegrid_borderless,
            treegrid_drag_drop=treegrid_drag_drop,
            treegrid_drag_cross_level=treegrid_drag_cross_level,
            treegrid_nowrap=treegrid_nowrap,
            treegrid_current_node=treegrid_current_node,
            treegrid_min_width=treegrid_min_width,
            treegrid_hover=treegrid_hover,
            show_header=show_header,
            **kwargs,
        )

    def _build_context_menu_html(self, menu_items, card_name):
        """Build context menu HTML from MenuItem/DividerItem objects.

        Dicts are skipped (handled by JS). MenuItems are rendered into
        a dropdown-menu div that the JS positions on right-click.
        """
        if not menu_items:
            return ''
        from django_menus.menu import HtmlMenu, BaseMenuItem
        # Filter to MenuItem/DividerItem objects only
        menu_objs = [i for i in menu_items if isinstance(i, BaseMenuItem)]
        if not menu_objs:
            return ''
        menu = HtmlMenu(request=self.request, template='dropdown',
                        menu_id=f'{card_name}_context_menu', no_hover=True)
        menu.add_items(*menu_objs)
        return menu.render()

    @staticmethod
    def _resolve_treegrid_data_mode(explicit_mode, data_url, static_data):
        """Infer data mode: url if a URL is given, static if data is given, else ajax."""
        if explicit_mode != 'ajax':
            return explicit_mode  # User explicitly chose
        if data_url:
            return 'url'
        if static_data:
            return 'static'
        return 'ajax'

    @staticmethod
    def _mark_current_node_ancestors(nodes, target_key):
        """Recursively mark ancestor nodes as expanded so target_key is visible on load."""
        for node in nodes:
            if node.get('key') == target_key:
                return True
            children = node.get('children')
            if children and CardMixin._mark_current_node_ancestors(children, target_key):
                node['expanded'] = True
                return True
        return False

    def treegrid_update_cell(self, card_name, key, field, value):
        """Add a command to update a single cell value in the treegrid.

        Example::

            self.treegrid_update_cell('my_tree', 'company_1', 'name', 'New Name')
            return self.command_response()
        """
        self.add_command('treegrid_update_cell', card=card_name, key=key, field=field, value=value)

    def treegrid_style_cell(self, card_name, key, field, bg=None, color=None,
                            css_class=None, remove_class=None):
        """Add a command to style a specific cell in the treegrid.

        Example::

            self.treegrid_style_cell('my_tree', 'company_1', 'status',
                                     bg='#d4edda', color='#155724')
            return self.command_response()
        """
        cmd = {'card': card_name, 'key': key, 'field': field}
        if bg:
            cmd['bg'] = bg
        if color:
            cmd['color'] = color
        if css_class:
            cmd['css_class'] = css_class
        if remove_class:
            cmd['remove_class'] = remove_class
        self.add_command('treegrid_style_cell', **cmd)

    def treegrid_style_row(self, card_name, key, bg=None, color=None,
                           css_class=None, remove_class=None):
        """Add a command to style an entire row in the treegrid.

        Example::

            self.treegrid_style_row('my_tree', 'company_1', bg='#fff3cd')
            return self.command_response()
        """
        cmd = {'card': card_name, 'key': key}
        if bg:
            cmd['bg'] = bg
        if color:
            cmd['color'] = color
        if css_class:
            cmd['css_class'] = css_class
        if remove_class:
            cmd['remove_class'] = remove_class
        self.add_command('treegrid_style_row', **cmd)

    def treegrid_reload_response(self, card_name, **kwargs):
        """Return a command response that reloads the specified treegrid.

        Can be combined with other commands, e.g.::

            from ajax_helpers.utils import toast_commands
            self.add_command(toast_commands(header='Saved', text='Done'))
            return self.treegrid_reload_response('my_tree')
        """
        self.add_command('reload_treegrid', card=card_name)
        return self.command_response(**kwargs) if kwargs else self.command_response()

    def treegrid_add_node(self, card_name, parent_key, node_data, mode='child'):
        """Add a command to insert a node into the treegrid.

        Args:
            card_name: The treegrid card name.
            parent_key: Key of the target node. None to add to root.
            node_data: Dict with node properties (title, key, folder, data, etc.)
            mode: 'child' (add as child), 'before', or 'after' the target node.
        """
        self.add_command('treegrid_add_node', card=card_name,
                         parent_key=parent_key, node_data=node_data, mode=mode)

    def treegrid_remove_node(self, card_name, key):
        """Add a command to remove a node from the treegrid."""
        self.add_command('treegrid_remove_node', card=card_name, key=key)

    def treegrid_move_node(self, card_name, key, target_key, mode='child'):
        """Add a command to move a node within the treegrid.

        Args:
            mode: 'child' (move into target), 'before', or 'after' the target.
        """
        self.add_command('treegrid_move_node', card=card_name,
                         key=key, target_key=target_key, mode=mode)

    def add_link_gallery_card(self, links, card_name=None, title='Links', show_image_names=False, **kwargs):
        """
        Adds a links gallery card with visual tiles for different link types.

        Each link dict should have:
          - 'url' (str): The link URL.
          - 'name' (str, optional): Display name for the link.
          - 'type' (str): One of 'image', 'data_sheet', 'product_page', 'other'.

        Images are shown as thumbnails with lightbox. Data sheets open in a new tab.
        Product pages and other links open in a new browser tab.

        Args:
            links (list[dict]): List of link dicts.
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. Defaults to 'Links'.
            show_image_names (bool, optional): Whether to show names below image thumbnails. Defaults to False.
            **kwargs: Additional keyword arguments passed to `add_card`.

        Returns:
            object: The card object, or None if links is empty.
        """
        if not links:
            # language=HTML
            html = '<div style="padding: 20px;"><p class="text-center">No links</p></div>'
            return self.add_card(
                card_name=card_name,
                title=title,
                group_type=CARD_TYPE_HTML,
                html=html,
                **kwargs,
            )
        # Assign image_index for lightbox navigation (only counting image-type links)
        image_idx = 0
        for link in links:
            if link.get('type') == 'image':
                link['image_index'] = image_idx
                image_idx += 1
        return self.add_card(
            card_name=card_name,
            title=title,
            template_name='image_gallery',
            extra_card_context={'links': links, 'show_image_names': show_image_names},
            **kwargs,
        )

    def add_image_gallery_card(self, images, card_name=None, title='Images', **kwargs):
        """
        Adds an image gallery card with thumbnail grid and lightbox modal.

        This is a convenience wrapper around ``add_link_gallery_card()`` for image-only galleries.

        Args:
            images (list[dict]): List of dicts with 'url' and optional 'name' keys.
            card_name (str, optional): Unique card identifier.
            title (str, optional): Card header title. Defaults to 'Images'.
            **kwargs: Additional keyword arguments passed to `add_card`.

        Returns:
            object: The card object, or None if images is empty.
        """
        if not images:
            # language=HTML
            html = '<div style="padding: 20px;"><p class="text-center">No images</p></div>'
            return self.add_card(
                card_name=card_name,
                title=title,
                group_type=CARD_TYPE_HTML,
                html=html,
                **kwargs,
            )
        return self.add_card(
            card_name=card_name,
            title=title,
            template_name='image_gallery',
            extra_card_context={'images': images},
            **kwargs,
        )

    def row_edit(self, **kwargs):
        """
        Saves a cell edited in place: the ``{row: 'edit'}`` command.

        The table, the column's index and the row's id all come from the page, so each is checked
        against the table as ``setup_datatable_cards`` builds it before a row is read. Only a column
        the table made editable (``edit_fields``) is saved: every column has ``alter_object``, and
        only those are drawn with an input. And only on a row the table's query gives, read as
        ``row_refresh`` reads it (the view's ``get_<table_id>_query`` where it has one, otherwise the
        table's own, with its filters). Any other column is refused (``PermissionDenied``); any
        other row, a malformed row id, or a table the view does not build is not found
        (``Http404``).

        The table's ``setup_table_<id>`` hook is not run a second time: ``setup_datatable_cards``
        ran it, and a second run would add every column again. The row comes back as
        ``row_refresh`` sends it, or as ``null`` when the edit took it out of the table.

        Args:
           **kwargs: ``row_data`` (the row as JSON), ``table_id``, ``row_no`` (e.g. ``'i12'``),
               and ``changed`` (a list whose first entry is the edited column's index).

        Returns:
           JsonResponse: A ``refresh_row`` command for the row.
        """
        self.setup_datatable_cards()
        table_id = kwargs.get('table_id')
        table = self.table_named(table_id)
        if table is None:
            raise Http404('No such table')
        changed = (kwargs.get('changed') or [None])[0]
        column = self.editable_column(table, changed)
        if column is None:
            raise PermissionDenied('The column is not editable')
        row_no = kwargs.get('row_no')
        if not self.table_shows_row(table_id, table, row_no):
            raise Http404('No such row in the table')
        row_object = table.model.objects.get(pk=int(row_no[1:]))
        row_data = json.loads(kwargs['row_data'])
        column.alter_object(row_object, row_data[int(changed)])
        return self.refresh_row_reply(table_id, table, row_no)

    @staticmethod
    def editable_column(table, index):
        """The table's column at this index when the table made it editable (``edit_fields``), else None."""
        try:
            index = int(index)
        except (TypeError, ValueError):
            return None
        if not 0 <= index < len(table.columns):
            return None
        column = table.columns[index]
        return column if column.column_name in getattr(table, 'edit_fields', []) else None

    def table_shows_row(self, table_id, table, row_no):
        """Whether the table's query, read as ``row_refresh`` reads it, gives the row ``row_no``
        names (``'i'`` and the row's primary key)."""
        if not (isinstance(row_no, str) and row_no.startswith('i') and 0 < len(row_no[1:]) <= 19
                and row_no[1:].isascii() and row_no[1:].isdecimal()):
            return False
        max_records, table.max_records = table.max_records, None
        try:
            rows = self.page_table_rows(table_id, table, int(row_no[1:]), field='pk')
            return rows.exists() if isinstance(rows, QuerySet) else bool(rows)
        finally:
            table.max_records = max_records

    def table_named(self, table_id):
        """The view's table with this id, or None: an id from the page may be anything, a list included."""
        return self.tables.get(table_id) if isinstance(table_id, str) else None

    def row_refresh(self, **kwargs):
        """
        Re-renders a single datatable row: the ``{row: 'refresh'}`` command.

        ajax_helpers' ``refresh_row`` posts it when called without ``data``, so a page can ask
        for one row to be repainted -- after something else changed it -- without a reload.
        The table comes from ``setup_datatable_cards``, which runs its ``setup_table_<id>`` hook as
        it builds the card, so the row comes back with the columns and filters the page drew it
        with. The hook is not run a second time: it adds columns, and would add them twice.

        The rows are read from the same query the page's table is: the view's
        ``get_<table_id>_query`` where it has one, as a ``datatable_data`` load uses, otherwise the
        table's own. That query is narrowed to the one row, so the table's filters still apply and
        a row they leave out is not served because it was asked for. The row is sent as the page
        gets the table's other rows (``page_rows``): escaped, where the table escapes its cells.

        Answers ``null`` rather than raising when there is nothing to repaint: no ``row_no``,
        a table this view does not build, a table with no id column, or a row that is no longer
        in the table (deleted, or filtered out since). The row then waits for the next reload.

        A ``seq`` the page sent comes back on the command, so a page with two refreshes of one
        row in flight can tell which reply is the newer.

        Args:
            **kwargs: ``row_no`` (the row's id as the table writes it, e.g. ``'i12'``), and
                optionally ``table_id`` (defaults to the view's first table) and ``seq``.

        Returns:
            JsonResponse: A ``refresh_row`` command for the row, or a ``null`` command.
        """
        row_no = kwargs.get('row_no')
        # isdecimal() alone also passes other scripts' digits, which int() does not always take.
        if not isinstance(row_no, str) or not (row_no[1:].isascii() and row_no[1:].isdecimal()):
            return self.command_response('null')
        self.setup_datatable_cards()
        table_id = kwargs.get('table_id') or next(iter(self.tables), None)
        table = self.table_named(table_id)
        if table is None:
            return self.command_response('null')
        return self.refresh_row_reply(table_id, table, row_no, seq=kwargs.get('seq'))

    def page_table_query(self, table_id, table):
        """The query the page's table reads its rows from: the view's ``get_<table_id>_query``
        where it has one, as a ``datatable_data`` load uses, otherwise the table's own.

        Call it with the table's ``max_records`` off: ``get_query`` slices to it, and a sliced
        query cannot be narrowed to one row.
        """
        view_kwargs = getattr(self, 'kwargs', None) or {}
        field_query = f'get_{table_id}_query'
        if hasattr(self, field_query):
            return getattr(self, field_query)(table, **view_kwargs)
        return table.get_query(**view_kwargs)

    def page_table_rows(self, table_id, table, value, field=None):
        """The rows of ``page_table_query`` whose ``field`` (the table's id column's field, unless
        given) is ``value``.

        An unsliced queryset is narrowed to them. Anything else the view's query hook hands over
        -- a list it made of the rows, a sliced or combined queryset -- cannot be narrowed, so its
        rows are searched by the table's id column, and rows collapsed into aggregates, which have
        no id, hold none. A table with no id column holds none either. Call it with the table's
        ``max_records`` off.
        """
        query = self.page_table_query(table_id, table)
        id_column = table.setup_column_id()
        if isinstance(query, QuerySet) and not query.query.is_sliced and not query.query.combinator:
            if field is None:
                if id_column is None:
                    return query.none()
                field = id_column.field
            return query.filter(**{field: value})
        if id_column is None:
            return []
        return [row for row in query if isinstance(row, dict) and row.get(id_column.field) == value]

    def refresh_row_reply(self, table_id, table, row_no, seq=None):
        """The ``refresh_row`` command for one row of a table ``setup_datatable_cards`` built, as
        ``row_refresh`` describes it, or a ``null`` command when there is no row to send.

        ``row_no`` must already be checked: ``'i'`` and ASCII digits.
        """
        id_column = table.setup_column_id()
        if id_column is None:
            return self.command_response('null')
        # Narrowed on the queryset rather than through the table's own `refresh_row_command`,
        # which writes the id into `table.filter` as a dict key -- raising on a table whose
        # filter is a Q -- and skips a view's `get_<table_id>_query`.
        max_records, table.max_records = table.max_records, None
        try:
            rows = page_rows(table, self.request, self.page_table_rows(table_id, table, int(row_no[1:])))
        finally:
            table.max_records = max_records
        if not rows:
            return self.command_response('null')
        command = {'function': 'refresh_row', 'row_no': row_no, 'data': rows[0], 'table_id': table.table_id}
        if seq is not None:
            command['seq'] = seq
        return JsonResponse([command], safe=False)

    def row_refresh_many(self, **kwargs):
        """
        Re-renders many datatable rows in one request: the ``{row: 'refresh_many'}`` command.

        django-advanced-datatables' ``refresh_rows`` command (1.0.12 and later) posts it when
        called without ``rows``. ``DatatableView`` answers it there, but a cards view builds its
        tables in ``setup_datatable_cards``, so this builds them the cards way and hands the
        reading to the table's own ``refresh_rows_command``.

        Unlike ``row_refresh``, a view's ``get_<table_id>_query`` is not read: the rows come
        from the table's own query and filters.

        A ``seq`` the page sent comes back on the command, as ``row_refresh`` does, so a page with
        two refreshes of one table in flight can tell which reply answers which. A ``table_id`` this
        view doesn't build is answered with no rows rather than ``null``, so a page waiting on its
        ``seq`` hears back.

        Args:
            **kwargs: ``row_nos`` (a list of row ids as the table writes them, e.g. ``'i12'``),
                and optionally ``table_id`` (defaults to the view's first table) and ``seq``.

        Returns:
            JsonResponse: A ``refresh_rows`` command, or a ``null`` command when ``row_nos`` is
            not a list, or no ``table_id`` is sent and the view builds no table.
        """
        row_nos = kwargs.get('row_nos')
        if not isinstance(row_nos, (list, tuple)):
            return self.command_response('null')
        self.setup_datatable_cards()
        table_id = kwargs.get('table_id') or next(iter(self.tables), None)
        if table_id is None:
            return self.command_response('null')
        table = self.table_named(table_id)
        if table is None:
            command = {'function': 'refresh_rows', 'table_id': table_id, 'rows': {}}
        else:
            command = table.refresh_rows_command(self.request, row_nos)
        if kwargs.get('seq') is not None:
            command['seq'] = kwargs['seq']
        return JsonResponse([command], safe=False)

    def datatable_sort(self, **kwargs):
        """Saves the order an ordered datatable card was dragged into: the ``{datatable: 'sort'}``
        command. A ``table_id`` that is not one of the view's cards with a table is not found."""
        self.setup_datatable_cards()
        table_id = kwargs.get('table_id')
        card = self.cards.get(table_id) if isinstance(table_id, str) else None
        if card is None or card.extra_card_info.get('datatable') is None:
            raise Http404('No such table')
        card.datatable_sort(**kwargs)

        return self.command_response('null')

    def reload_card(self, card_code):
        """Add a command to tell the client to reload a specific card via AJAX.

        Usage from any button handler:
            def button_save(self, **kwargs):
                # ... save logic ...
                self.reload_card('my_card')
                return self.command_response('null')
        """
        self.add_command('reload_card', card=card_code)

    def button_reload_card(self, **kwargs):
        card_code = kwargs.get('card')
        if not hasattr(self, 'object') and hasattr(self, 'get_object'):
            self.object = self.get_object()
        self.rebuild_cards()
        card = self.cards.get(card_code)
        if card is not None:
            section = find_section(self, card)
            if section is not None:
                # A card in an add_sections() stack of this build: its header is the section's,
                # outside the card, so it is redrawn too -- the title, menu and actions may have
                # changed -- and the card is drawn as its section draws it, without a header.
                check_section_ids(card, [section])
                # The header first, then the body, which carries the fold script: the body's own
                # scripts (a search box's) bind to the new header's controls, and a section the
                # script opens re-measures the new body. The body is the section's -- the card
                # in its #<code>_ajax wrapper where it reloads -- so one selector serves both.
                self.add_command('html', selector=f'#{section.id}-header', html=section.render_header())
                return self.command_response('html', selector=f'#{section.id}-body',
                                             html=section.render_body(redraw=True))
            return self.command_response('html', selector=f'#{card.code}_ajax', html=card._render_template())
        return self.command_response('null')

    def button_accordion_load(self, **kwargs):
        """AJAX handler to load an accordion panel's content on first expand."""
        accordion_code = kwargs.get('accordion')
        panel_id = kwargs.get('panel_id')
        if not hasattr(self, 'object') and hasattr(self, 'get_object'):
            self.object = self.get_object()
        self.rebuild_cards()
        accordion = self.cards.get(accordion_code)
        if accordion is not None:
            for panel in accordion.extra_card_info.get('initialized_panels', []):
                if panel['id'] == panel_id and panel.get('card'):
                    html = panel['card'].render()
                    return self.command_response('html', selector=f'#{panel_id}_content', html=html)
        return self.command_response('null')
