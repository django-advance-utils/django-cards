import _string
import datetime
import json
import math
from decimal import Decimal
import re
import string
from html import unescape
import dataclasses
from dataclasses import dataclass, field

from ajax_helpers.html_include import pip_version
from ajax_helpers.utils import random_string
from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db.models import QuerySet
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.utils.functional import Promise
from django.utils.html import conditional_escape, strip_tags
from django.utils.safestring import SafeData, mark_safe
from django.utils.timesince import timesince
from django.utils.text import slugify
from django_datatables.columns import ColumnBase
from django_datatables.datatables import DatatableTable
from django_datatables.plugins.reorder import Reorder
from django_datatables.reorder_datatable import OrderedDatatable, reorder
from django_menus.menu import HtmlMenu

from cards.packs import pack_class, resolve_template
from cards.render_scope import emit_once, get_render_scope


def _pk_value(model, pk):
    """``pk`` as the model's primary key field reads it, or None where it cannot be read."""
    try:
        return model._meta.pk.to_python(pk)
    except (TypeError, ValueError, OverflowError, ValidationError):
        return None


def sort_data_within(model, sort_data, rows):
    """``sort_data`` -- the ``[position, pk]`` pairs a drag posts -- less any pair naming a row outside ``rows``.

    The pks come from the page, so a drag is kept to the rows it was shown: ``rows`` is a queryset of ``model``,
    narrowed to the posted pks in the database, or anything else that gives the shown rows (instances, or dicts with
    a ``pk``), searched here with each pk read as the model's primary key field reads it.

    A payload whose pairs, positions or pks cannot be read, or that has a negative position, is dropped whole, so
    ``reorder`` writes nothing for it whichever django-advanced-datatables release is installed: 1.0.13's ``reorder``
    checked no position, and 1.0.14's let a negative one through, each saving row by row, so a bad one was written up
    to the failure. A position too large for the order field is still passed on, and fails at the save: from 1.0.15
    that save is rolled back whole, while earlier releases keep the rows saved before it.
    """
    try:
        pairs = [(int(position), model._meta.pk.to_python(pk)) for position, pk in sort_data or ()]
    except (TypeError, ValueError, OverflowError, ValidationError):
        return []
    if any(position < 0 for position, _ in pairs):
        return []
    if isinstance(rows, QuerySet) and not rows.query.is_sliced and not rows.query.combinator:
        shown = set(rows.filter(pk__in={pk for _, pk in pairs}).values_list('pk', flat=True))
    else:
        shown = {_pk_value(model, row.get('pk') if isinstance(row, dict) else getattr(row, 'pk', None))
                 for row in rows} - {None}
    return [[position, pk] for position, pk in pairs if pk in shown]


def json_for_script(value):
    """json.dumps hardened for embedding inside a <script> element.

    These blobs reach the page through mark_safe, so the JSON text itself must not be able
    to close the script element or open a tag: a node title containing '</script>' would
    otherwise end the script mid-JSON and hand the rest of the value to the HTML parser.
    The escapes are ordinary JSON string escapes, so json.loads and a JS engine both read
    back the original characters. The templates splice this text into the script as a JavaScript
    literal, not through JSON.parse; json.dumps's default ensure_ascii escapes U+2028 and U+2029,
    which older engines would otherwise read as line breaks inside that literal.
    """
    return (json.dumps(value)
            .replace('<', '\\u003c')
            .replace('>', '\\u003e')
            .replace('&', '\\u0026'))


#: The digits of a css hex colour: 3, 4, 6 or 8 of them (#rgb, #rgba, #rrggbb, #rrggbbaa).
HEX_COLOUR_DIGITS = r'(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})'

#: The functions a colour may be built from. Anything else is refused -- ``url()``,
#: ``image-set()`` and ``element()`` reach for something off the page, and ``expression()`` runs.
_COLOUR_FUNCTIONS = frozenset({
    'rgb', 'rgba', 'hsl', 'hsla', 'hwb', 'lab', 'lch', 'oklab', 'oklch', 'color', 'color-mix',
    'light-dark', 'var', 'calc',
})
#: Every character a colour may hold. No semicolon, colon, quote, backslash, brace or angle bracket,
#: so nothing can end the declaration, start another, or leave the attribute.
_COLOUR_CHARS = re.compile(r'[0-9A-Za-z#.,%/+\- ()_]+')
_COLOUR_TOKEN = re.compile(r'([A-Za-z][A-Za-z0-9-]*)?\(|\)| ')


#: A ``background`` may also be a gradient, as a banner's is documented to be.
_BACKGROUND_FUNCTIONS = _COLOUR_FUNCTIONS | frozenset({
    'linear-gradient', 'radial-gradient', 'conic-gradient',
    'repeating-linear-gradient', 'repeating-radial-gradient', 'repeating-conic-gradient',
})


def _banner_filters(filters):
    """``add_banner_tiles(filters=...)`` as ``(key, label)`` pairs: a bare key is its own label."""
    if isinstance(filters, str) or not isinstance(filters, (list, tuple)):
        raise TypeError(f'filters is a list of keys or (key, label) pairs; got {filters!r}')
    pairs = []
    for entry in filters:
        if isinstance(entry, (list, tuple)):
            if len(entry) != 2:
                raise ValueError(f'A filter is a key or a (key, label) pair; got {entry!r}')
            key, label = entry
        else:
            key, label = entry, entry
        pairs.append((str(key), label))
    return pairs


def css_background(background):
    """``background`` when it is safe to write into a ``style`` as a ``background``, else ``None``.

    :func:`_checked_css`'s rules, with the gradient functions allowed as well, and the shorthand's
    other parts: layers side by side (``linear-gradient(...), linear-gradient(...)``) and the
    position, size and repeat keywords (``#e6f0fb center / cover no-repeat``). Still no ``url()``:
    a banner image has a field of its own.
    """
    return _checked_css(background, _BACKGROUND_FUNCTIONS, single=False, max_length=500)


def css_colour(colour):
    """``colour`` when it is one css colour that is safe to write into a ``style``, else ``None``.

    :func:`_checked_css`'s rules, as a single value: a name (``green``, ``currentColor``), ``#``
    and hex digits, or one of `_COLOUR_FUNCTIONS` -- nested, with a fallback, in modern syntax:
    ``var(--ok, green)``, ``rgb(var(--r) 0 0)``, ``oklch(70% 0.1 150)``,
    ``color-mix(in srgb, red, blue)``. Not a gradient: that is a background, not a colour.
    """
    return _checked_css(colour, _COLOUR_FUNCTIONS, single=True, max_length=200)


def _checked_css(value, functions, single, max_length):
    """``value`` if it is safe to write into a ``style`` attribute as a property's value, else ``None``.

    A value handed to a card is printed inside ``style="..."``, where html-escaping is the wrong
    tool: the character that does the damage is a semicolon, and escaping leaves it alone, so a
    stored ``red;position:fixed;inset:0`` would arrive as more declarations and lift the element
    over the page. So the shape is checked instead, and anything else dropped, which a template
    draws as no value at all.

    The rules: only `_COLOUR_CHARS` (nothing that can end the declaration, start another or
    leave the attribute); every function one of ``functions``, its brackets balanced, a ``var()``
    naming a custom property; every ``#`` followed by 3, 4, 6 or 8 hex digits. With ``single``,
    one value and no more -- a name, a hex colour or one function -- as a colour is. No longer
    than ``max_length``, so a stored value cannot make the check, or the page, carry an essay.
    Checked for
    safety rather than validity: a malformed value that gets through is one the browser ignores.
    """
    if value is None:
        return None
    value = str(value).strip()
    if not value or len(value) > max_length or not _COLOUR_CHARS.fullmatch(value):
        return None
    if not all(re.fullmatch(HEX_COLOUR_DIGITS, digits) for digits in re.findall(r'#([0-9A-Za-z]*)', value)):
        return None
    if '(' not in value and ')' not in value:
        if single:
            return value if re.fullmatch('#' + HEX_COLOUR_DIGITS + '|[A-Za-z]+', value) else None
        return value
    depth = 0
    for match in _COLOUR_TOKEN.finditer(value):
        token = match.group(0)
        if token == ' ':
            if single and depth == 0:  # two values side by side, not one colour
                return None
        elif token == ')':
            depth -= 1
            if depth < 0:
                return None
        else:
            name = (match.group(1) or '').lower()
            if name not in functions:
                return None
            if name == 'var' and not value[match.end():].lstrip().startswith('--'):
                return None
            depth += 1
    if depth or (single and not value.endswith(')')):
        return None
    return value


def _is_percentage(value):
    """Whether ``value`` reads as a finite number, as a progress bar's width must."""
    try:
        return math.isfinite(float(str(value).strip()))
    except (TypeError, ValueError):
        return False


def escape_value(value):
    """`value` as ``{{ value }}`` prints it: escaped, unless it is marked safe.

    A row's value and label are text unless they say otherwise. Markup handed to a card has
    to be marked safe where it is made -- ``mark_safe``, ``format_html``, a rendered template
    or menu -- and everything else is escaped, both where the templates print a row and
    where the card builds markup around a value itself (``html_override``, a row style, the
    many-to-many badges, a merged row). Anything that is not a string is ``str()``'d first,
    as the template engine does, so an object whose ``__str__`` returns safe markup (an
    html_classes element) is still markup.
    """
    if not isinstance(value, str):
        value = str(value)
    return conditional_escape(value)


class _RowStyleFormatter(string.Formatter):
    """Fills a row style's placeholders, each one as ``{{ }}`` would print it.

    A row style is the caller's markup with ``{value}``, ``{label}`` and the like in it. The
    markup is trusted; what fills it is escaped unless it is marked safe, and so is anything
    looked up on it -- ``{value[v1]}`` on a dict value, ``{value.name}`` on an object. A
    placeholder nothing fills reads as empty.

    An attribute whose name starts with an underscore is never looked up, and reads as empty
    too. The style is a format string, so text written into it -- rather than put in a
    placeholder -- is handed the format mini-language, and ``{label.__init__.__globals__}``
    walks from a value to module globals and on to settings.
    """

    def get_value(self, key, args, kwargs):
        return kwargs.get(key, '')

    def get_field(self, field_name, args, kwargs):
        first, rest = _string.formatter_field_name_split(field_name)
        obj = self.get_value(first, args, kwargs)
        for is_attribute, key in rest:
            if is_attribute:
                if key.startswith('_'):
                    return '', first
                obj = getattr(obj, key)
            else:
                obj = obj[key]
        return obj, first

    def format_field(self, value, format_spec):
        if not format_spec:
            return escape_value(value)
        # A spec pads or cuts, so it goes on the text before that is escaped -- after, it
        # could cut an entity in half -- and on markup as it stands.
        text = value if isinstance(value, str) else str(value)
        formatted = format(text, format_spec)
        return mark_safe(formatted) if hasattr(text, '__html__') else escape_value(formatted)


_row_style_formatter = _RowStyleFormatter()


class _MenuWrapper:
    """Decorates a menu, passing every attribute read, write and delete through to it.

    So a wrapper is a drop-in wherever the menu was: forwarding reads alone holds only until
    something assigns to it -- the value lands on the wrapper, reads back off the wrapper, and the
    menu never sees it (``compare_full_path`` set on a wrapped tab menu was lost that way, and no
    tab came back active). The names in ``_OWN`` are the wrapper's own.
    """

    _OWN = frozenset({'_menu'})

    def __init__(self, html_menu):
        object.__setattr__(self, '_menu', html_menu)

    def __getattr__(self, name):
        # Only reached for a name the wrapper does not have. One of its own missing means the
        # instance is being built without __init__ -- copy, deepcopy and unpickle all do -- and
        # reading `_menu` here would come straight back, forever.
        if name in self._OWN:
            raise AttributeError(name)
        return getattr(self._menu, name)

    def __setattr__(self, name, value):
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._menu, name, value)

    def __delattr__(self, name):
        if name in self._OWN:
            object.__delattr__(self, name)
        else:
            delattr(self._menu, name)


def visible_menu_items(menu):
    """The items of ``menu`` that will be drawn, decided as django-menus decides when it renders.

    ``test_visible(request)`` is what ``HtmlMenu.render`` asks of each item: it resolves a callable
    ``visible`` and, for a link, the target view's ``view_permission`` and the current view's
    ``menu_permissions``. An item without it (a stand-in) is read by its ``visible`` alone.
    """
    request = getattr(menu, 'request', None)
    items = []
    for item in getattr(menu, 'menu_items', None) or ():
        if hasattr(item, 'test_visible'):
            visible = item.test_visible(request) and item.visible
        else:
            visible = getattr(item, 'visible', True)
        if visible:
            items.append(item)
    return items


class TabMenuWithSubRow(_MenuWrapper):
    """A card's tab bar with a second, quieter row of tabs under it.

    For a group of pages under a top tab (Summary, Items, Money... and under Summary its own
    Summary and Settings). A card carries one ``tab_menu``, which every card template prints, so
    this renders both rows from that one slot: the top menu as it is, then the sub menu in a
    ``django-card__sub-tabs`` row styled in ``cards.css``. It composes with
    :class:`ScrollableTabMenu`, which then holds the top row only.

    Whether the second row is drawn is decided when it renders, as django-menus decides which
    tabs to draw: only when the top row shows a tab and the sub row shows two or more. A single
    sub tab repeats the top tab it sits under and is noise; and a tab hidden by ``visible`` or a
    view's permissions, or one added to the menu after the card was built, counts as it will draw.

    Reads pass to the top menu; a setting written through it (``compare_full_path``) is written to
    both rows, so the two match the url the same way; ``sub_menu`` reads and replaces the second.
    """

    _OWN = _MenuWrapper._OWN | {'_sub_menu'}

    def __init__(self, html_menu, sub_menu):
        super().__init__(html_menu)
        object.__setattr__(self, '_sub_menu', sub_menu)

    @property
    def sub_menu(self):
        return self._sub_menu

    def __setattr__(self, name, value):
        if name == 'sub_menu':
            object.__setattr__(self, '_sub_menu', value)
        elif name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._menu, name, value)
            setattr(self._sub_menu, name, value)

    def __delattr__(self, name):
        if name in self._OWN:
            object.__delattr__(self, name)
        else:
            delattr(self._menu, name)
            if hasattr(self._sub_menu, name):
                delattr(self._sub_menu, name)

    def render(self):
        top = self._menu.render()
        if not visible_menu_items(self._menu) or len(visible_menu_items(self._sub_menu)) < 2:
            return top
        return mark_safe(f'{top}<div class="django-card__sub-tabs">{self._sub_menu.render()}</div>')


class ScrollableTabMenu(_MenuWrapper):
    """
    Wraps an HtmlMenu tab menu to add left/right scroll buttons when tabs overflow.

    Drop-in replacement for the HtmlMenu assigned to card.tab_menu. All attribute
    access falls through to the underlying menu so existing code is unaffected.
    The scroll buttons are hidden when not needed and update automatically on resize.

    Usage — pass ``scrollable_tab_menu=True`` to ``add_card()`` or any convenience
    method that accepts ``**kwargs`` (e.g. ``add_treegrid_card``).
    """

    def render(self):
        inner = self._menu.render()
        uid = 'stm_' + random_string()
        css_url = static('cards/scrollable_tab_menu/scrollable_tab_menu.css')
        js = (
            "(function(){"
            f"var c=document.getElementById('{uid}');"
            "function i(c){"
            "var w=c.querySelector('.stm__wrapper'),"
            "u=w&&w.querySelector('ul'),"
            "l=c.querySelector('.stm__btn--left'),"
            "r=c.querySelector('.stm__btn--right');"
            "if(!w||!u||!l||!r)return;"
            "function p(){"
            "var o=u.scrollWidth>u.clientWidth+1;"
            "l.classList.toggle('stm__btn--visible',o&&u.scrollLeft>0);"
            "r.classList.toggle('stm__btn--visible',o&&u.scrollLeft+u.clientWidth<u.scrollWidth-1);}"
            "l.addEventListener('click',function(){u.scrollBy({left:-120,behavior:'smooth'});});"
            "r.addEventListener('click',function(){u.scrollBy({left:120,behavior:'smooth'});});"
            # Open showing the active tab. A card re-rendered over ajax gets a new bar scrolled to
            # the start, so a tab reached by scrolling right was off screen the moment it was
            # picked. Centred rather than put at an edge, so a button that appears once it
            # scrolls cannot cover it. Scrolling shows or hides the buttons, which changes the
            # strip's width, so it is measured again after each move; a few passes settle it.
            # Done once the strip overflows and has been placed. Until then (a bar in a hidden
            # tab pane or modal measures 0; one inserted before its stylesheet applies has not
            # yet stopped wrapping) it is tried again from the ResizeObserver. The strip's own
            # scrollLeft is set rather than scrollIntoView, which would scroll the page too.
            "var a=u.querySelector('.nav-link.active,.active>.nav-link'),d=!a;"
            "function s(){"
            "if(d||!u.clientWidth||u.scrollWidth<=u.clientWidth+1)return;"
            "for(var n=0;n<3;n++){var ar=a.getBoundingClientRect(),ur=u.getBoundingClientRect();"
            "if(ar.left>=ur.left-1&&ar.right<=ur.right+1)break;"
            "u.scrollLeft+=ar.left-ur.left-(u.clientWidth-ar.width)/2;p();}"
            "d=true;}"
            "u.addEventListener('scroll',p);"
            "if(window.ResizeObserver)new ResizeObserver(function(){p();s();}).observe(w);"
            "p();s();"
            "}"
            "if(c)i(c);"
            "else document.addEventListener('DOMContentLoaded',function(){"
            f"var c=document.getElementById('{uid}');if(c)i(c);}});"
            "})();"
        )
        return mark_safe(
            f'<link rel="stylesheet" href="{css_url}">'
            f'<div class="stm" id="{uid}">'
            f'<button class="stm__btn stm__btn--left" tabindex="-1" aria-label="Scroll tabs left">'
            f'<i class="fas fa-chevron-left"></i></button>'
            f'<div class="stm__wrapper">{inner}</div>'
            f'<button class="stm__btn stm__btn--right" tabindex="-1" aria-label="Scroll tabs right">'
            f'<i class="fas fa-chevron-right"></i></button>'
            f'</div>'
            f'<script>{js}</script>'
        )


CARD_TYPE_STANDARD = 1
CARD_TYPE_DATATABLE = 2
CARD_TYPE_ORDERED_DATATABLE = 3
CARD_TYPE_HTML = 4
CARD_TYPE_LIST_SELECTION = 5
CARD_TYPE_CARD_GROUP = 6
CARD_TYPE_CARD_LAYOUT = 7
CARD_TYPE_CARD_MESSAGE = 8
CARD_TYPE_LINKED_DATATABLES = 9
CARD_TYPE_ACCORDION = 10
CARD_TYPE_PANEL_LAYOUT = 11
CARD_TYPE_IFRAME = 12
CARD_TYPE_TREEGRID = 13
CARD_TYPE_RAIL = 14

# Opt-in card chrome. None keeps the Bootstrap `.card` border; 'thin' is a 1px
# hairline like the purchase-order detail boxes; 'none' drops the box entirely
# so a card can be just icons (or any other content) sitting on the page.
CARD_BORDER_THIN = 'thin'
CARD_BORDER_NONE = 'none'
CARD_BORDER_CSS_CLASSES = {
    CARD_BORDER_THIN: 'django-card--thin-border',
    CARD_BORDER_NONE: 'django-card--borderless',
}
CARD_CSS_MARK = '_django_cards_css_rendered'
# The stylesheet is injected by hand rather than through lib_include, so it has to carry
# its own cache-buster: without one a browser holding the previous release's copy styles
# this release's markup, which is worse than having no stylesheet at all. Same ?v= the
# sibling libraries put on theirs.
CARD_CSS_VERSION_QS = f'?v={pip_version("django-cards")}'


def normalize_card_border(border):
    """Map add_card(border=...) to 'thin', 'none', or None (default chrome).

    A caller flipping the option from a flag can have that flag either way round, so
    False/0 (and 'false'/'off'/'0') mean "no chrome at all" while True/1 (and
    'true'/'on'/'1') mean "whatever the default chrome is" -- the same answer as None.
    """
    if border is None or border == 'default':
        return None
    if border is False or border == 0:
        return CARD_BORDER_NONE
    if border is True or border == 1:
        return None
    if isinstance(border, str):
        value = border.lower().strip()
        if value in ('none', 'off', 'false', '0'):
            return CARD_BORDER_NONE
        if value == CARD_BORDER_THIN:
            return CARD_BORDER_THIN
        if value in ('default', 'true', 'on', '1'):
            return None
    raise ValueError(
        f"Unknown card border {border!r}. Use None, True, 'thin', or 'none'."
    )


def card_css_once(request=None):
    """The shared card stylesheet, emitted once per request when a bordered card renders.

    Falls back to the request when there is no render scope, matching the treegrid
    shared-asset tag: outside a request cycle there is nothing to mark, and carrying a
    second copy of a stylesheet the browser has already cached beats a page with none.
    """
    return emit_once(CARD_CSS_MARK, request, lambda: render_to_string(
        'cards/standard/_card_css.html', {'card_css_version_qs': CARD_CSS_VERSION_QS}))


@dataclass
class Tile:
    """One tile in an :meth:`CardBase.add_tiles` grid -- a small card standing for one object.

    Every field but ``key`` is optional, and a tile draws only the parts it was given::

        Tile(key='colour_finish_12', heading='Brass', subheading='Satin',
             meta=['£3.00', ('none in stock', 'text-danger')],
             image_url='/media/finishes/satin.jpg', badge='Default',
             edit_url="javascript:django_modal.show_modal('colour_finish_modal-12')",
             tooltip='Brass / Satin')

    Args:
        key (str): Stable identifier for this tile; becomes the tile's DOM id, so it has to
            be unique on the page. Usually the object's pk with a prefix.
        heading (str, optional): The tile's first line. Escaped.
        heading_html (str, optional): The tile's first line as markup, for a heading that is
            built rather than written -- a swatch carrying an inline background colour, say.
            Rendered unescaped; see the warning below. Used instead of ``heading``, not
            alongside it: pass one or the other.
        subheading (str, optional): A second, quieter line under the heading. Escaped.
        meta (list, optional): Short lines under the heading -- a price, a stock figure. Each
            entry is either a string or a ``(text, css_class)`` pair when the line needs a
            class of its own (``'text-danger'`` on an out-of-stock line, say). Escaped.
        image_url (str, optional): A thumbnail drawn under the meta lines.
        badge (str, optional): A flag drawn last, in a Bootstrap badge. Escaped.
        edit_url (str, optional): Where the pencil in the tile's top-right corner goes. No
            pencil is drawn without one. A plain href, so a ``javascript:`` URL that opens a
            modal works as well as a real one.
        tooltip (str, optional): The tile's ``title``, and the alt text of its image. Escaped.
        css_class (str, optional): Extra classes on the tile, for whatever only this caller
            styles.

    Warning:
        ``heading_html`` is the one field rendered as-is; everything else is escaped by the
        template. It is named for what it does so that putting user-entered text through it
        is an obvious mistake rather than an invisible one. Build it with
        :func:`~django.utils.html.format_html` (or escape the parts yourself) and never pass
        a value that came from a form or a model field straight into it.
    """

    key: str
    heading: str = None
    heading_html: str = None
    subheading: str = None
    meta: list = field(default_factory=list)
    image_url: str = None
    badge: str = None
    edit_url: str = None
    tooltip: str = None
    css_class: str = None

    @classmethod
    def build(cls, tile):
        """Return `tile` as a Tile, accepting a dict of the same fields for convenience.

        A dict goes through the constructor rather than being used as-is, so a misspelled key
        raises here instead of quietly rendering a tile with the field missing.
        """
        if isinstance(tile, cls):
            return tile
        if isinstance(tile, dict):
            return cls(**tile)
        raise TypeError(f'add_tiles() takes Tile objects or dicts of Tile fields, not '
                        f'{type(tile).__name__}')

    @property
    def meta_lines(self):
        """`meta` as {'text', 'css_class'} dicts.

        Normalised here rather than in the template because a template cannot tell a bare
        string from a (text, css_class) pair without a filter to do it.
        """
        lines = []
        for line in self.meta or ():
            if isinstance(line, (list, tuple)):
                if len(line) != 2:
                    raise ValueError(f'A meta line pair is (text, css_class); got {line!r}')
                text, css_class = line
            else:
                text, css_class = line, None
            lines.append({'text': text, 'css_class': css_class or ''})
        return lines


class CardSection:
    """One folding section of an :meth:`CardBase.add_sections` stack: a card under a header.

    The header is a toggle holding the section's title (and the card's ``header_icon``), the
    card's own header controls -- its menu, search box, export and reload buttons -- outside it, as
    a button may not hold links or other buttons, and a chevron. The body is the card drawn without
    its own header, for this render only: the card itself is not changed.

    A section is made fresh each build, as its card is: a card is stacked once, in the build that
    made it, and drawn only there. The title, menu and folding are read from the card when the
    section is drawn, so a change made in ``cards_ready()`` reaches the header as it reaches the body.

    Args:
        card (CardBase): The card whose body is the section's. Not one built ``collapsed=``: the
            section is its fold.
        title (str, optional): The header's text, instead of the card's title. One of the two is
            needed, as the toggle is named by it. Escaped unless marked safe.
        menu (HtmlMenu or list, optional): Buttons beside the toggle instead of the card's own
            menu; a list is made a button group, as ``add_card(menu=[...])`` makes one.
        folded (bool, optional): Whether it starts folded, instead of whether the card is empty
            (``add_card(is_empty=True)``).
    """

    def __init__(self, card, title=None, menu=None, folded=None):
        if not all(hasattr(card, name) for name in ('render', 'code', 'as_menu')):
            raise TypeError(f'A section is a card, a dict of CardSection fields or a CardSection; got {card!r}')
        self.card = card
        self._title = title
        self._menu = card.as_menu(menu)
        self._folded = folded

    @classmethod
    def build(cls, entry):
        """A section from a card, a dict of these fields, or a section; ``None`` for ``None``."""
        if entry is None or isinstance(entry, cls):
            return entry
        if isinstance(entry, dict):
            if 'card' not in entry:
                raise ValueError(f'A section dict needs its card: {entry!r}')
            unknown = set(entry) - {'card', 'title', 'menu', 'folded'}
            if unknown:
                raise ValueError(f'A section dict takes card, title, menu and folded; got {sorted(unknown)}')
            return cls(**entry)
        return cls(card=entry)

    @property
    def title(self):
        # A title given here is escaped by the template's {{ }} unless marked safe; the card's own
        # was made text-unless-marked-safe when the card was built.
        return self._title if self._title is not None else getattr(self.card, 'title', None)

    @property
    def menu(self):
        return self._menu if self._menu is not None else getattr(self.card, 'menu', None)

    @property
    def folded(self):
        if self._folded is not None:
            return bool(self._folded)
        return bool(getattr(self.card, 'is_empty', False))

    @property
    def id(self):
        # A hyphen, which a card's code (a slug of underscores, or a card_name) does not carry,
        # so a section's ids cannot be another card's.
        return f'{self.card.code}-section'

    @property
    def ids(self):
        """Every DOM id the section writes, checked against the view's card names."""
        return {self.id, f'{self.id}-header', f'{self.id}-body', f'{self.id}-toggle'}

    @property
    def full_controls(self):
        """Whether the card's own template draws search and export and loads their scripts.

        Its ``templates`` entry says so (``'header_controls': True``: the default and table
        templates), read from cards' own where a subclass's ``templates`` leaves the flag out; a
        card whose template carries them some other way sets ``section_header_controls`` on
        itself. A section over any other card offers its reload button alone, as the card's own
        header did: a search box or export button there would have nothing behind it.
        """
        card = self.card
        own = getattr(card, 'section_header_controls', None)
        if own is not None:
            return bool(own)
        entry = card.templates.get(card.template_name or card.template_defaults.get(card.group_type))
        if entry is not None and 'header_controls' in entry:
            return bool(entry['header_controls'])
        # Otherwise by the template file that will render: cards' own default and table templates
        # carry them, whether named by key ('table'), through a subclass entry that left the flag
        # out, or by path ('cards/standard/table.html'). A subclass entry naming a template of its
        # own is not assumed to.
        return card.template_path in _header_control_templates()

    def has_controls(self, full_controls):
        """Whether the card has header controls besides its menu: what the section header draws,
        given whether its template carries search and export (`full_controls`)."""
        card = self.card
        if getattr(card, 'ajax_reload', False):
            return True
        return full_controls and bool(getattr(card, 'searchable', False) or getattr(card, 'exportable', False))

    def render_body(self, redraw=False):
        """The card, without its own header: the section's is the one it shows.

        ``redraw`` is a reload's, sent after the redrawn header: the body then puts back the fold
        the reader left the section in (or the server's, where they chose none), so a section it
        opens re-measures the new body's datatables, and the body's own scripts (a search box's)
        bind to the new header's controls.
        """
        html = self.card.render({'show_header': False})
        if not redraw:
            return html
        return mark_safe(f'{html}' + render_to_string('cards/standard/_section_redraw_script.html',
                                                      {'section': self}))

    def render_header(self):
        """The section's header, inside its ``-header`` element: what a reload redraws.

        Read from the card now, so the title is checked now: one set in ``cards_ready()`` counts,
        and one cleared there is caught.
        """
        if not self.title:
            raise ValueError(f'The section for card {self.card.code!r} has no title, and its toggle is '
                             f'named by one: give the card a title, or the section one')
        # The menu drawn once, and its markup what says whether there is one: drawing it is what
        # asks every item's permissions, so asking first as well would ask twice.
        menu = self.menu
        menu_html = menu.render() if menu else ''
        has_menu = bool(str(menu_html).strip())
        full_controls = self.full_controls
        return mark_safe(render_to_string('cards/standard/_section_header.html', {
            'section': self, 'card': self.card, 'request': self.card.request,
            'menu_html': menu_html, 'has_actions': has_menu or self.has_controls(full_controls),
            'full_controls': full_controls}))


def _header_control_templates():
    """The paths of cards' own templates that draw search and export (``'header_controls'``). Read
    each time, so an entry a project adds to ``CardBase.templates`` later counts."""
    return frozenset(entry['name'] for entry in CardBase.templates.values() if entry.get('header_controls'))


def build_sections(entries, register=True):
    """:class:`CardSection` objects for ``entries`` (cards, dicts or sections), skipping ``None``.

    A builder that decided it had nothing to add can hand back ``None`` in its place; it is left
    out, as a card group leaves one out. Every entry is checked, against this stack and the others
    built on the view this build: a card is in one place on a page. For a template of an
    application's own that wants the sections without a card around them: build them here, in
    ``setup_cards()`` (keeping them on the view), and include
    ``cards/standard/_section_stack_body.html`` with ``sections=`` them. An ajax reload of a section's
    card rebuilds the cards through ``setup_cards()``, and finds the card's section there.
    """
    sections = [section for section in (CardSection.build(entry) for entry in entries or ()) if section is not None]
    if register:
        _validate_sections(sections)
        _register_stack(sections[0].card.view if sections else None, sections)
    return sections


SECTION_SCRIPT_MARK = '_django_cards_section_script_rendered'
RAIL_SCRIPT_MARK = '_django_cards_rail_script_rendered'

#: Where a view keeps what it built this build (`_this_build`): ``(cards dict, {'stacks': [...],
#: 'layouts': [...]})`` -- its section stacks, each a list of sections, and its panel layouts. What
#: says a card is placed already, and where an ajax reload finds a card's section. ``build_cards``
#: starts it again, so it only ever holds the cards of the build in hand.
SECTION_STACKS = '_django_cards_section_stacks'


def _this_build(view):
    """What ``view`` keeps of this build: its section stacks and its panel layouts. Tied to the
    ``view.cards`` dict they were built in, so a view that starts its cards again by any route --
    ``rebuild_cards()``, or a handler of its own setting ``self.cards = {}`` -- starts them again."""
    if view is None:
        return None
    kept = getattr(view, SECTION_STACKS, None)
    cards = getattr(view, 'cards', None)
    if kept is None or kept[0] is not cards:
        kept = _new_build(view)
    return kept[1]


def _new_build(view):
    kept = (getattr(view, 'cards', None), {'stacks': [], 'layouts': []})
    setattr(view, SECTION_STACKS, kept)
    return kept


def _stacks(view):
    """This build's section stacks on ``view``, each a list of sections."""
    build = _this_build(view)
    return build['stacks'] if build is not None else None


def register_panel_layout(view, layout):
    """Record a panel layout built on ``view`` this build, so a card in one of its regions is known to
    be placed there (``CardMixin.add_panel_layout`` does)."""
    build = _this_build(view)
    if build is not None:
        build['layouts'].append(layout)


def reset_section_stacks(view):
    """Start what ``view`` keeps of the build again: ``CardMixin.build_cards`` does, so building the
    cards a second time into the same ``cards`` dict does not find the first build's stacks."""
    _new_build(view)


def _register_stack(view, sections):
    stacks = _stacks(view)
    if stacks is not None and not any(stack is sections for stack in stacks):
        stacks.append(sections)


def find_section(view, card):
    """The section ``card`` is in on ``view`` this build, or None."""
    for stack in _stacks(view) or ():
        for section in stack:
            if section.card is card:
                return section
    return None


def _panel_cards(panels, nested=True):
    """The cards of an accordion's or a rail's panels; with ``nested``, a rail's nested columns' too
    (an accordion draws no nested panels, so a card listed in one is not placed)."""
    if not isinstance(panels, (list, tuple)):
        return
    for panel in panels:
        if isinstance(panel, dict):
            if panel.get('card') is not None:
                yield panel['card']
            if nested:
                yield from _panel_cards(panel.get('panels'))


def placements(view):
    """The ids of every card placed on ``view`` this build somewhere other than a section stack:
    its card groups, a layout or group card's child groups, an accordion's panels, and a panel
    layout's regions and tabs."""
    placed = set()
    if view is None:
        return placed
    for groups in (getattr(view, 'card_groups', None) or {}).values():
        for group in groups:
            placed.update(id(card) for card in group.get('cards', ()))
    for holder in (getattr(view, 'cards', None) or {}).values():
        for group in getattr(holder, 'child_card_groups', None) or ():
            placed.update(id(card) for card in group.get('cards', ()))
        placed.update(id(card) for card in _panel_cards((getattr(holder, 'extra_card_info', None) or {}).get('panels'),
                                                        nested=getattr(holder, 'group_type', None) == CARD_TYPE_RAIL))
    for layout in (_this_build(view) or {}).get('layouts', ()):
        placed.update(id(card) for card in layout.placed_cards())
    return placed


def refuse_if_stacked(view, card, where):
    """Raise if ``card`` is in a section stack on ``view`` this build: placing it ``where`` too
    would draw it twice, with its DOM ids there twice."""
    if card is not None and find_section(view, card) is not None:
        raise ValueError(f'Card {card.code!r} is in a section stack, and is drawn there; it cannot go '
                         f'in {where} too, or its DOM ids are there twice')


def _validate_sections(sections, stack=None):
    """Raise, before anything is changed, for a section stack that would put a card in two places,
    hold itself, fold a card that folds itself, or write an id another card, table or section on
    the page has."""
    view = stack.view if stack is not None else (sections[0].card.view if sections else None)
    existing = [section for built in (_stacks(view) or ()) for section in built]
    placed = placements(view)
    taken_cards = {id(section.card) for section in existing}
    taken_ids = {section.id for section in existing}
    seen = set()
    section_ids = set()
    for section in sections:
        stacked = section.card
        if stack is not None and (stacked is stack or _stack_holds(stacked, stack)):
            raise ValueError(f'Card {stack.code!r} cannot hold a stack that holds itself')
        if getattr(stacked, 'enable_collapse', False):
            raise ValueError(f'Card {stacked.code!r} was built collapsed=, so it folds itself; in a stack the '
                             f'section is its fold -- build it without, and fold the section ({{"folded": True}})')
        if id(stacked) in seen or id(stacked) in taken_cards:
            raise ValueError(f'Card {stacked.code!r} is in a section stack already; a card is in one '
                             f'place on a page, or its DOM ids are there twice')
        if id(stacked) in placed:
            raise ValueError(f'Card {stacked.code!r} is placed on the page already (a card group, a layout, '
                             f'an accordion or a panel region), and is drawn there; a card is in one '
                             f'place on a page, or its DOM ids are there twice')
        seen.add(id(stacked))
        # By id as well as by card: two cards may share a code (two untitled cards, say), and a
        # section's ids are made from it.
        if section.id in section_ids or section.id in taken_ids:
            raise ValueError(f'Two sections on the page would be {section.id!r}: their cards share the '
                             f'code {stacked.code!r}; give one a card_name of its own')
        section_ids.add(section.id)
    if sections:
        owner = stack if stack is not None else sections[0].card
        extra = {stack_id(stack)} if stack is not None else {own_stack_id(sections)}
        check_section_ids(owner, sections, extra)


def own_stack_id(sections):
    """The DOM id of a stack drawn in a template of an application's own, with no card around it."""
    return f'{sections[0].id}-stack' if sections else ''


def has_own_body(card):
    """Whether ``card`` already has a body a section stack would take the place of: an empty card's
    message, rows, a datatable, tiles or banner tiles, or a type other than a standard card. A
    ``template_name`` it was given is the caller's to check (``add_sections`` does): a stack card
    has one of its own."""
    info = getattr(card, 'extra_card_info', None) or {}
    return bool(getattr(card, 'is_empty', False) or card.group_type != CARD_TYPE_STANDARD or card.rows
                or info.get('datatable') is not None or info.get('tiles') or info.get('banner_tiles'))


def _refuse_if_stack(card):
    """Raise if ``card`` holds a section stack: another body would drop the stack."""
    if 'sections' in (getattr(card, 'extra_card_info', None) or {}):
        raise ValueError(f'Card {card.code!r} holds a section stack, which is its body; give the '
                         f'other content a card of its own in the stack')


def stack_id(card):
    """The DOM id of ``card``'s section stack, around its sections."""
    return f'{card.code}-sections'


def check_section_ids(card, sections, extra=()):
    """Raise if an id the stack (``extra``) or one of its ``sections`` writes is a card name on the
    view, or a datatable's id there."""
    view = card.view
    taken = set(getattr(view, 'cards', None) or {})
    for key, table in (getattr(view, 'tables', None) or {}).items():
        taken.update({key, getattr(table, 'table_id', key)})
    ids = set(extra).union(*(section.ids for section in sections))
    clash = ids & taken
    if clash:
        raise ValueError(f'Section ids {sorted(clash)} are card names on this view')


def _stack_holds(card, target, _seen=None):
    """Whether ``card``'s own section stack holds ``target``, at any depth."""
    _seen = _seen if _seen is not None else set()
    if id(card) in _seen:
        return False
    _seen.add(id(card))
    info = getattr(card, 'extra_card_info', None) or {}
    for section in info.get('sections', ()):
        if section.card is target or _stack_holds(section.card, target, _seen):
            return True
    return False


class _SectionsHtml:
    """An add_sections() card's body, rendered the first time the card's template reads it.

    The card's html template prints ``extra_card_info.html``, and Django calls a callable it is
    handed there, so this is stored as the bound `render`: the sections' cards are drawn when the
    card is, after ``cards_ready()``, and once -- a second read returns the same markup. It reads
    the card's sections when it renders, so one serves every ``add_sections()`` call.
    """

    def __init__(self, card):
        self.card = card
        self.rendered = None
        self.rendering = False

    def render(self):
        if self.rendered is None:
            if self.rendering:
                # add_sections() refuses a stack inside itself; this is the backstop, for one made
                # some other way, rather than recursing until Python gives up.
                raise ValueError(f'The section stack of card {self.card.code!r} contains itself')
            self.rendering = True
            try:
                self.rendered = self._render()
            finally:
                self.rendering = False
        return self.rendered

    def _render(self):
        card = self.card
        sections = card.extra_card_info.get('sections', [])
        if has_own_body(card):
            # Another body added some way the add_* methods do not guard: the stack is the body,
            # and the html template that draws it has no place for another.
            raise ValueError(f'Card {card.code!r} holds a section stack, and was also given a body of its own '
                             f'after it (rows, a table, tiles, or made empty or another type); put that '
                             f'in a card of its own in the stack')
        # Again now, against every card the view ended up with: one added after add_sections(),
        # later in setup_cards() or in cards_ready(), could take a section's id.
        check_section_ids(card, sections, {stack_id(card)})
        return mark_safe(render_to_string('cards/standard/_section_stack_body.html', {
            'sections': sections, 'request': card.request, 'django_cards_stack_id': stack_id(card)}))


#: The attributes a BannerAction may carry: ``data-*`` and ``aria-*`` only, so nothing passed in
#: can be an event handler (``onclick``) or replace what the button is (``href``, ``class``).
_ACTION_ATTRIBUTE = re.compile(r'^(data|aria)-[a-z0-9][a-z0-9-]*$')


@dataclass
class BannerAction:
    """A button on a :class:`BannerTile`: a link with ``url``, or with no ``url`` a
    ``<button type="button">`` the page's own script answers, found by its ``attrs``::

        BannerAction('Start this course', icon='fas fa-arrow-right', attrs={'data-course-button': 'start'})
        BannerAction('Save for later', icon='far fa-bookmark', attrs={'data-course-button': 'save'})
        BannerAction('Locked', icon='fas fa-lock', disabled=True)

    A press that changes something belongs on a button, not a link: a link is followed again by
    a refresh, Back or a double-click, and prefetched, with no CSRF check.

    Args:
        label (str): The button's text. Escaped.
        url (str, optional): Where a link goes. Escaped; as with ``BannerTile.action_url``, a
            ``javascript:`` URL is allowed, so build it in code.
        icon (str, optional): Icon classes, drawn after the label on a main button and before it
            on a secondary one.
        css_class (str, optional): The button's classes. Left as None, it takes the tile's own
            (``BannerTile.action_classes``) as a main button, or the quiet link style as a
            secondary one.
        attrs (dict, optional): ``data-*`` and ``aria-*`` attributes. Their values are escaped;
            any other name raises.
        disabled (bool, optional): Draw it greyed out and not pressable: a button gets
            ``disabled``, a link loses its ``href``.
    """
    label: str
    url: str = None
    icon: str = None
    css_class: str = None
    attrs: dict = field(default_factory=dict)
    disabled: bool = False

    def __post_init__(self):
        if not isinstance(self.attrs or {}, dict):
            raise TypeError(f'BannerAction attrs is a dict; got {type(self.attrs).__name__}')
        for name in self.attrs or {}:
            if not isinstance(name, str) or not _ACTION_ATTRIBUTE.match(name):
                raise ValueError(f'A BannerAction attribute is data-* or aria-*; got {name!r}')

    @classmethod
    def build(cls, action):
        """An action from a BannerAction or a dict of its fields."""
        if isinstance(action, cls):
            return action
        if isinstance(action, dict):
            return cls(**action)
        raise TypeError(f'A banner tile action is a BannerAction or a dict of its fields, not '
                        f'{type(action).__name__}')

    @property
    def is_link(self):
        return self.url is not None

    @property
    def attr_items(self):
        return sorted((self.attrs or {}).items())


def _feed_text(text):
    """A feed row's line as plain text for the export: markup only where it was marked safe -- tags taken off and
    entities turned back -- and a plain line as it stands, '<' and all."""
    if isinstance(text, SafeData):
        return unescape(re.sub(r'<[^>]+>', '', str(text)))
    return str(text)


#: The entry options that put a link, a button or a popover in an entry, which a fact column that is itself a
#: link cannot hold (``add_facts``), and the markup that does the same in an entry's html.
_LINKING_ENTRY_OPTIONS = ('link', 'value_link', 'menu', 'copy_to_clipboard', 'auto_link', 'popover')
_LINKING_MARKUP = re.compile(r'<(a|button)[\s>]', re.IGNORECASE)


def _shown(value):
    """A value a feed or a fact column draws as text: a number (0 too) as its digits, so a falsy one is not
    dropped; text that is only blanks, as nothing."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, str) and not value.strip():
        return None
    return value


#: What each of ``FEED_TONES`` says, for a reader who cannot see the dot's colour: drawn as hidden text.
FEED_TONE_LABELS = {'done': 'Done', 'muted': 'System', 'notice': 'Note', 'todo': 'To do', 'late': 'Late'}


#: The dots a feed row can carry (``FeedItem.tone``): done or logged, the system's, a note to
#: notice, one still to do, and one gone by. Anything else is the caller's own, styled by them.
FEED_TONES = ('done', 'muted', 'notice', 'todo', 'late')


@dataclass
class FeedItem:
    """One row of an :meth:`CardBase.add_feed` feed: what happened, when, and who or what it
    concerned, on a rail of dots down the side::

        FeedItem('Bob Freeman became a qualified Estimator', when='10 Nov 2026', avatar='BF')
        FeedItem('Call: price agreed', when='Today 10:40', meta='Phone call · Tom', tone='done',
                 body=format_html('<p>{}</p>', text), actions=[BannerAction('Open', url=url)])

    A row with a ``body`` or ``actions`` opens with a press to show them; one without opens
    nothing, and with a ``url`` is a link.

    Args:
        text (str): The row's line. Escaped unless marked safe.
        when (str, optional): When it happened, already formatted, at the line's end.
        meta (str, optional): A small line under it: its type, who, what it was against.
        badges (list, optional): Small labels after the line: a text, or a ``(text, tone)`` pair
            whose tone is one of ``FEED_TONES``.
        tone (str, optional): The row's dot: one of ``FEED_TONES``, or a class of the caller's
            own (``django-card__feed-row--<tone>``). Left as None, the dot is plain.
        avatar (str, optional): Initials in a circle in place of the dot -- for who did it.
        icon (str, optional): An icon in the circle in place of the dot.
        url (str, optional): The row is a link there. Only when it opens nothing: a row with a
            ``body`` or ``actions`` is not a link (put a link among its ``actions``).
        body (str, optional): What the row shows when opened. Escaped unless marked safe.
        actions (list, optional): :class:`BannerAction` buttons (or dicts of them) shown when
            the row is opened.
        css_class (str, optional): Classes added to the row.
    """
    text: str
    when: str = None
    meta: str = None
    badges: list = field(default_factory=list)
    tone: str = None
    avatar: str = None
    icon: str = None
    url: str = None
    body: str = None
    actions: list = field(default_factory=list)
    css_class: str = None

    def __post_init__(self):
        if self.text is None or (isinstance(self.text, str) and not self.text.strip()):
            raise ValueError('A feed row needs its text')
        for name in ('when', 'meta', 'avatar', 'body'):
            setattr(self, name, _shown(getattr(self, name)))
        actions = self.actions
        if isinstance(actions, (BannerAction, dict)):  # one action, not in a list
            actions = [actions]
        self.actions = [BannerAction.build(action) for action in actions or []]
        badges = self.badges
        if isinstance(badges, (str, Promise)):  # one badge, a lazy translation too, not one per letter
            badges = [badges]
        elif isinstance(badges, tuple) and len(badges) == 2 and all(isinstance(b, (str, Promise)) for b in badges):
            raise ValueError(f'Feed badges are a list: put the (text, tone) pair {badges!r} in one')
        try:
            badges = list(badges or [])
        except TypeError:
            raise ValueError(f'Feed badges are a list of texts or (text, tone) pairs, not {badges!r}') from None
        self.badges = []
        for badge in badges:
            if isinstance(badge, (tuple, list)):
                if len(badge) != 2:
                    raise ValueError(f'A feed badge is a text or a (text, tone) pair, not {badge!r}')
                text, tone = badge
            else:
                text, tone = badge, None
            text = _shown(text)
            if text is None or text == '':
                continue  # no badge for nothing
            self.badges.append((text, tone))

    @property
    def tone_label(self):
        """What the dot's colour says, in words, for a screen reader; None for a tone of the caller's own."""
        return FEED_TONE_LABELS.get(self.tone)

    @property
    def opens(self):
        return bool(self.body) or bool(self.actions)

    @property
    def badge_items(self):
        """``(text, tone)`` pairs, a bare text having taken no tone (``__post_init__``)."""
        return self.badges


@dataclass
class BannerTile:
    """One card in an :meth:`CardBase.add_banner_tiles` grid -- a large tile with a banner.

    For a list of courses, products or articles (a coloured banner, a title, a short
    description, a few stats, a progress bar and an action button), but nothing is fixed:
    every field but ``key`` is optional, and a tile draws only what it was given (the
    compact and detail layouts always draw their banner, in the default gradient if no banner
    field is set)::

        BannerTile(key='course_12', title='Getting Started',
                   description='This course covers the first steps, from setting up...',
                   banner_label='Projects', banner_icon='fas fa-folder-open',
                   step='Step 1 of 2', badge='Required for your role',
                   stats=[('fas fa-play-circle', '13 lessons'),
                          ('fas fa-question-circle', '8 quizzes')],
                   progress=0, status='Not started',
                   footer_label='Projects', footer_icon='fas fa-folder-open',
                   action_label='Start', action_url='/courses/12/')

    Args:
        key (str): Stable identifier; becomes the tile's DOM id, so it has to be unique on
            the page.
        title (str, optional): The tile's heading. Escaped.
        title_html (str, optional): The heading as markup, for one with a word in italics
            (``format_html('Learn <em>every</em> part of {}', product)``). Rendered unescaped;
            see the warning below. Used instead of ``title``, not alongside it.
        description (str, optional): A short paragraph under the title, cut to two lines by
            the stylesheet; the full text stays in the tile's ``title`` attribute. Escaped.
        banner_label (str, optional): Upper-case caption in the banner's bottom-left. Escaped.
        banner_icon (str, optional): Icon classes (``'fas fa-folder-open'``) drawn beside the
            caption and again, large and faded, on the banner's right.
        banner_background (str, optional): CSS ``background`` for the banner -- a colour or a
            gradient. Defaults to the stylesheet's blue gradient. It is written into a ``style``
            attribute, so it is checked (:func:`css_background`): anything that is not a colour
            or a gradient is dropped, and the banner keeps the default.
        image_url (str, optional): A banner image, drawn instead of the background and icon.
        step (str, optional): A flag in the banner's top-left (``'Step 1 of 2'``). Escaped.
        badge (str, optional): A pill under the description (``'Required for your role'``).
            Escaped.
        stats (list, optional): Short facts in a row under the badge. Each is a string or an
            ``(icon_classes, text)`` pair. Escaped.
        progress (int, optional): 0-100. A progress bar is drawn whenever this is not None,
            so 0 draws an empty bar -- pass None for no bar at all.
        status (str, optional): A quiet line under the progress bar (``'Not started'``).
            Escaped.
        footer_label (str, optional): Text in the footer's left (a category). Escaped.
        footer_icon (str, optional): Icon classes drawn before ``footer_label``.
        action_label (str, optional): The footer button's text. No button without one.
        action_url (str, optional): Where the button goes. A plain href, so a ``javascript:``
            URL that opens a modal works as well as a real one.
        action_css_class (str, optional): The button's classes. Left as None, they follow
            the layout at render time: ``'btn btn-sm btn-outline-primary'`` in the compact
            layout, ``'btn btn-primary'`` (full width) in the detail one, and each other
            layout's own button style.
        css_class (str, optional): Extra classes on the tile.
        layout (str, optional): ``'compact'`` (the default) is the grid tile: stats in a row,
            the button in the footer. ``'detail'`` is the single-item sidebar: stats one per
            line, a full-width button under them, then ``secondary_label`` and ``note``.
            ``'highlight'`` is a tile filled with ``banner_background`` (a purple gradient by
            default) in place of a banner: ``banner_icon``/``banner_label`` as a small
            upper-case line over the title and description, then ``status``, ``progress`` and
            a white button pinned to the bottom -- a learning path at the head of a grid.
            ``'feature'`` is a wide promotional slide: title, description and button on the
            left over a ``banner_background`` tint, and on the right decorative shapes with
            ``banner_icon`` in a white tile (no icon draws a single grey shape). Meant for a
            slider (``add_banner_tiles(slider=True)``); in a grid it takes the whole row.
            ``'plain'`` is text only, with no box: a large title and a quieter description (and
            an optional link), to introduce the tiles after it in a grid.
            ``'showcase'`` is a wide dark panel: title, description, ``points`` in two columns
            and a white button on the left; on the right a mosaic of a tall ``banner_icon``
            panel, a small diagram of ``flow`` names joined by lines, and a ``panel_icon``
            panel. Any panel not given is left out. In a grid it takes the whole row.
        banner_url (str, optional): Makes the banner a link, with a round play button over
            its middle -- a course preview.
        banner_caption (str, optional): Text under the play button (``'Preview this course'``).
            Without it or ``banner_label``, the banner link is named for screen readers by
            the title (``title_html``'s text, if that is how it is given), or ``'Preview'``.
            Escaped.
        callout_title, callout_text (str, optional): A tinted box under the banner (``'On your
            Estimator path'`` / ``'Step 1 of 2, required for your role.'``). Escaped.
        callout_icon (str, optional): Icon classes drawn at the callout's left.
        callout_link_label, callout_link_url (str, optional): A link at the end of the
            callout's text (``'See your path'``).
        secondary_label, secondary_url (str, optional): A quiet link under the button
            (``'Save for later'``).
        secondary_icon (str, optional): Icon classes drawn before ``secondary_label``.
        note (str, optional): A small centred line at the bottom (``'Your progress is saved as
            you go.'``). Escaped.
        points (list, optional): The showcase layout's list. Each is ``(icon_classes, text)``
            or ``(icon_classes, text, colour)``, the colour filling the icon's circle; without
            one the circles take turns through four soft colours. The text is escaped; the
            colour is written into a ``style`` attribute, so it is checked (:func:`css_background`),
            and one that is not a colour or a gradient takes its turn like a point given none.
        flow (list, optional): Names drawn as boxes joined by lines in a showcase panel
            (``['CRM', 'Projects', 'Gantt']``). Escaped.
        panel_icon (str, optional): Icon classes for the showcase's small icon panel.
        url (str, optional): Makes the whole tile a link (compact and detail layouts): a click
            anywhere on it but its own buttons follows it. Escaped, like the other URLs.
        locked (bool or str, optional): The tile is not open yet. It is drawn faded with a lock
            in its banner, and nothing on it is a link: not ``url``, not ``banner_url``. Text is
            the reason, shown in place of the status and progress (``'Finish step 2 first'``)
            and as the lock's tooltip. The compact layout drops its button; the detail layout
            draws it disabled, with a lock, and drops the secondary ones.
        action (BannerAction, optional): The tile's button, in place of ``action_label`` and
            ``action_url`` -- for a ``<button>`` the page's script answers rather than a link.
        secondary_actions (list, optional): The detail layout's further quiet buttons, each a
            :class:`BannerAction`, after ``secondary_label``'s link if there is one.
        filter_keys (list, optional): The ``add_banner_tiles(filters=...)`` keys this tile is
            shown under. A tile with none shows only under the All button.

    Warning:
        ``title_html`` is the one field rendered as-is, for the same reason as
        ``Tile.heading_html``: build it with :func:`~django.utils.html.format_html` and never
        pass a value from a form or a model field straight into it.

        The URL fields (``action_url``, ``banner_url``, ``callout_link_url``,
        ``secondary_url``, ``image_url``) are escaped, but escaping does not stop a
        ``javascript:`` URL, which they allow on purpose, as ``Tile.edit_url`` does. Build
        them in code, and never pass in a URL a user typed without checking its scheme.

    The detail layout, as a sidebar on a course's own page::

        BannerTile(key='course_12', title=None, layout='detail',
                   banner_icon='fas fa-folder-open', banner_url=course.preview_url,
                   banner_caption='Preview this course',
                   callout_icon='fas fa-route', callout_title='On your Estimator path',
                   callout_text='Step 1 of 2, required for your role.',
                   callout_link_label='See your path', callout_link_url=path_url,
                   stats=[('far fa-play-circle', '13 lessons in 2 sections'),
                          ('far fa-question-circle', '8 quizzes to check your understanding'),
                          ('fas fa-award', 'Certificate of completion')],
                   action_label='Start this course', action_url=course.start_url,
                   secondary_label='Save for later', secondary_icon='far fa-bookmark',
                   secondary_url=save_url, note='Your progress is saved as you go.')
    """

    LAYOUTS = ('compact', 'detail', 'highlight', 'feature', 'plain', 'showcase')
    # The showcase points' icon circles, in turn, when a point names no colour of its own.
    POINT_COLOURS = ('#e3cde6', '#fbe3a1', '#c9ecd8', '#dfe3ea')

    key: str
    title: str = None
    title_html: str = None
    description: str = None
    banner_label: str = None
    banner_icon: str = None
    banner_background: str = None
    image_url: str = None
    step: str = None
    badge: str = None
    stats: list = field(default_factory=list)
    progress: int = None
    status: str = None
    footer_label: str = None
    footer_icon: str = None
    action_label: str = None
    action_url: str = None
    action_css_class: str = None
    css_class: str = None
    layout: str = 'compact'
    banner_url: str = None
    banner_caption: str = None
    callout_title: str = None
    callout_text: str = None
    callout_icon: str = None
    callout_link_label: str = None
    callout_link_url: str = None
    secondary_label: str = None
    secondary_url: str = None
    secondary_icon: str = None
    note: str = None
    points: list = field(default_factory=list)
    flow: list = field(default_factory=list)
    panel_icon: str = None
    url: str = None
    locked: object = None
    action: object = None
    secondary_actions: list = field(default_factory=list)
    filter_keys: list = field(default_factory=list)

    ACTION_CSS_CLASSES = {'detail': 'btn btn-primary',
                          'highlight': 'btn django-card__banner-tile-highlight-action',
                          'feature': 'btn django-card__banner-tile-feature-action',
                          'plain': 'django-card__banner-tile-plain-action',
                          'showcase': 'btn django-card__banner-tile-showcase-action',
                          }

    def __post_init__(self):
        if self.layout not in self.LAYOUTS:
            raise ValueError(f'BannerTile layout is one of {self.LAYOUTS}; got {self.layout!r}')
        # Check the list and number fields now, so bad input fails where the tile is built
        # rather than as a 500 when the page renders -- whichever layout the tile has. A bare
        # string is refused: iterated, it would draw a stat, point or box per character.
        for name in ('stats', 'points', 'flow'):
            value = getattr(self, name)
            if value is not None and not isinstance(value, (list, tuple)):
                raise TypeError(f'BannerTile {name} is a list; got {type(value).__name__} {value!r}')
        for name in ('secondary_actions', 'filter_keys'):
            value = getattr(self, name)
            if value is not None and not isinstance(value, (list, tuple)):
                raise TypeError(f'BannerTile {name} is a list; got {type(value).__name__} {value!r}')
        if self.action is not None:
            self.action = BannerAction.build(self.action)
        self.secondary_actions = [BannerAction.build(action) for action in self.secondary_actions or ()]
        self.filter_keys = [str(key) for key in self.filter_keys or ()]
        self.stat_items
        self.point_items
        self.progress_percent

    @property
    def action_classes(self):
        """`action_css_class`, or the layout's default -- worked out here, not in __post_init__,
        so a tile whose layout changes later (dataclasses.replace) gets that layout's button."""
        if self.action_css_class is not None:
            return self.action_css_class
        return self.ACTION_CSS_CLASSES.get(self.layout, 'btn btn-sm btn-outline-primary')

    @property
    def plain_title(self):
        """The title as plain text -- `title`, or `title_html` with its tags stripped -- for
        places markup cannot go, such as the banner link's aria-label."""
        if self.title:
            return self.title
        if self.title_html:
            return unescape(strip_tags(self.title_html)).strip() or None
        return None

    @property
    def heading(self):
        """The tile's title: `title_html` as-is (see the class's warning), else `title`, which
        the template escapes."""
        if self.title_html:
            return mark_safe(self.title_html)
        return self.title

    @property
    def is_detail(self):
        return self.layout == 'detail'

    @property
    def is_highlight(self):
        return self.layout == 'highlight'

    @property
    def is_feature(self):
        return self.layout == 'feature'

    @property
    def is_plain(self):
        return self.layout == 'plain'

    @property
    def is_showcase(self):
        return self.layout == 'showcase'

    @property
    def point_items(self):
        """`points` as {'icon', 'text', 'colour'} dicts, colours filled in turn where missing."""
        items = []
        for index, point in enumerate(self.points or ()):
            if not isinstance(point, (list, tuple)) or len(point) not in (2, 3):
                raise ValueError(f'A point is (icon_classes, text) or (icon_classes, text, colour); '
                                 f'got {point!r}')
            icon, text = point[0], point[1]
            # Written into `style="background: ..."`, so checked as a background (a gradient
            # fills a circle as well as a colour does); one that is not takes its turn from
            # POINT_COLOURS as a point with none does.
            colour = css_background(point[2]) if len(point) == 3 else None
            if colour is None:
                colour = self.POINT_COLOURS[index % len(self.POINT_COLOURS)]
            items.append({'icon': icon or '', 'text': text, 'colour': colour})
        return items

    @property
    def background_css(self):
        """`banner_background` as the templates write it into a ``style``: checked by
        :func:`css_background`, so one that is not a colour or a gradient is dropped and the
        banner keeps the stylesheet's own, as if none had been given."""
        return css_background(self.banner_background)

    @property
    def has_panels(self):
        return bool(self.banner_icon or self.flow or self.panel_icon)

    @property
    def has_title(self):
        return bool(self.title or self.title_html)

    @property
    def has_callout(self):
        return bool(self.callout_title or self.callout_text or self.callout_link_label)

    @classmethod
    def build(cls, tile):
        """Return `tile` as a BannerTile, accepting a dict of the same fields; see Tile.build."""
        if isinstance(tile, cls):
            return tile
        if isinstance(tile, dict):
            return cls(**tile)
        raise TypeError(f'add_banner_tiles() takes BannerTile objects or dicts of BannerTile '
                        f'fields, not {type(tile).__name__}')

    @property
    def stat_items(self):
        """`stats` as {'icon', 'text'} dicts, for the same reason as Tile.meta_lines."""
        items = []
        for stat in self.stats or ():
            if isinstance(stat, (list, tuple)):
                if len(stat) != 2:
                    raise ValueError(f'A stat pair is (icon_classes, text); got {stat!r}')
                icon, text = stat
            else:
                icon, text = None, stat
            items.append({'icon': icon or '', 'text': text})
        return items

    @property
    def progress_percent(self):
        """`progress` clamped to 0-100 and rounded, so a bad figure cannot push the bar out
        of its track and 99.6 is not drawn as 99."""
        if self.progress is None:
            return None
        try:
            progress = float(self.progress)
        except (TypeError, ValueError):
            raise ValueError(f'BannerTile progress is a number from 0 to 100 or None; '
                             f'got {self.progress!r}') from None
        if progress != progress:  # NaN
            raise ValueError('BannerTile progress is a number from 0 to 100 or None; got NaN')
        return round(max(0, min(100, progress)))  # clamp first: rounding an infinity raises

    @property
    def has_footer(self):
        """The compact layout's footer row; the others draw their button in the body."""
        if self.is_highlight or self.is_feature or self.is_plain or self.is_showcase:
            return False
        if self.is_detail:
            return bool(self.footer_label or self.footer_icon)
        return bool(self.footer_label or self.footer_icon or self.main_action)

    @property
    def is_locked(self):
        return bool(self.locked)

    @property
    def locked_text(self):
        """What a locked tile says in place of its status: ``locked`` itself when it is text."""
        return self.locked if isinstance(self.locked, str) else None

    @property
    def link_url(self):
        """The whole tile's link: ``url``, but none while the tile is locked."""
        return None if self.is_locked else self.url

    @property
    def banner_link_url(self):
        return None if self.is_locked else self.banner_url

    @property
    def main_action(self):
        """The tile's button as a :class:`BannerAction`: ``action``, or one made from
        ``action_label`` and ``action_url``. A locked tile's is drawn disabled in the detail
        layout, which is about one item and should say it cannot be started, and left out of the
        others, whose lock says as much."""
        if self.action is not None:
            action = self.action
        elif self.action_label:
            # The detail and plain layouts have always drawn an arrow after the label.
            arrow = 'fas fa-arrow-right' if self.is_detail or self.is_plain else None
            action = BannerAction(self.action_label, url=self.action_url or '#', icon=arrow,
                                  css_class=self.action_css_class)
        else:
            return None
        if self.is_locked:
            if not self.is_detail:
                return None
            return dataclasses.replace(action, url=None, attrs={}, disabled=True, icon='fas fa-lock')
        return action

    @property
    def main_action_classes(self):
        action = self.main_action
        return action.css_class if action is not None and action.css_class else self.action_classes

    @property
    def secondary_items(self):
        """The detail layout's quiet buttons under the main one: ``secondary_label``'s link first,
        then ``secondary_actions``. None while the tile is locked."""
        if self.is_locked:
            return []
        items = []
        if self.secondary_label:
            items.append(BannerAction(self.secondary_label, url=self.secondary_url or '#', icon=self.secondary_icon))
        return items + list(self.secondary_actions)

    @property
    def filter_json(self):
        """``filter_keys`` as JSON, for the ``data-`` attribute the filter buttons read."""
        return json.dumps(self.filter_keys)


class CardBase:
    """
    Card Framework for Django Views

    This module defines the `CardBase` class and associated constants used to render
    dynamic, configurable card-style UI components within Django views. Cards are modular
    HTML blocks that support various types of content presentation, such as:

    - Object detail fields (label/value pairs)
    - Data tables (including sortable and reorderable variants)
    - HTML fragments
    - Selectable lists
    - Grouped or nested card layouts

    Each card type supports advanced features such as:
    - Custom row styles and templates
    - Bootstrap-compatible layout options
    - Action button menus and tabbed interfaces
    - Auto-fetching of model field values with display formatting
    - Integration with django-datatables and django-menus

    Card rendering is customizable via Django templates and context injection,
    enabling easy reuse across views for admin dashboards, detail views, and inspectors.

    Common use cases include:
    - Object inspectors in a detail view
    - Nested layout containers in dashboards
    - Scrollable list selections with detail-on-click
    - Tabbed or collapsible card groups

    Main Classes:
        - `CardBase`: Core card logic for managing structure, rendering, and content population.

    Constants:
        - `CARD_TYPE_STANDARD`: Standard label/value detail card
        - `CARD_TYPE_DATATABLE`: Embedded datatable
        - `CARD_TYPE_ORDERED_DATATABLE`: Datatable with drag-and-drop ordering
        - `CARD_TYPE_HTML`: Arbitrary HTML card
        - `CARD_TYPE_LIST_SELECTION`: Scrollable list of items (click to trigger detail)
        - `CARD_TYPE_CARD_GROUP`: Group of cards rendered together
        - `CARD_TYPE_CARD_LAYOUT`: Nested layout container for arranging child card groups

    Intended to be used in combination with views that inherit from `CardList`, `CardTree`, or
    custom mixins providing card construction logic.

    """
    # `header_controls`: the template draws the search and export controls and loads the scripts
    # behind them, so an add_sections() header may offer them for a card using it (CardSection).
    templates = {'default': {'name': 'cards/standard/default.html', 'header_controls': True,
                             'context': {'card_css_class': 'card django-card',
                                         'card_body_css_class': 'card-body cards-list',
                                         'item_css_class': 'list-group-item'}},
                 'default_body': {'name': 'cards/standard/default_body.html',
                                  'context': {'card_body_css_class': 'card-body cards-list',
                                              'item_css_class': 'list-group-item'}},
                 'table': {'name': 'cards/standard/table.html', 'header_controls': True,
                           'context': {'card_css_class': 'card django-card',
                                       'card_body_css_class': 'card-body cards-list',
                                       'table_css_class': 'table'}},
                 'table_body': {'name': 'cards/standard/table_body.html'},
                 'datatable': {'name': 'cards/standard/datatable.html',
                               'context': {'card_css_class': 'card django-card',
                                           'card_body_css_class': 'card-body cards-list'}},
                 'html': {'name': 'cards/standard/html.html',
                          'context': {'card_css_class': 'card django-card',
                                      'card_body_css_class': 'card-body cards-list'}},
                 'card_group': {'name': 'cards/standard/card_group.html',
                                'context': {'card_css_class': 'card django-card',
                                            'card_body_css_outer_class': 'card-body',
                                            'card_body_css_inner_class': 'row cards-list'}},
                 'card_layout': {'name': 'cards/standard/card_group.html',
                                 'context': {'card_body_css_outer_class': '',
                                             'card_css_class': '',
                                             'card_body_css_inner_class': 'row'}},
                 'list_selection': {'name': 'cards/standard/list_selection.html',
                                    'context': {'card_css_class': 'card django-card',
                                                'card_link_css_class': 'list-group-item cards-list-group-item',
                                                'card_body_css_class': 'overflow-auto',
                                                'card_body_css_style': 'height: calc(100vh - 150px);',
                                                'enable_reorder': False,
                                                'modal': False}},
                 'list_selection_reorder': {'name': 'cards/standard/list_selection.html',
                                          'context': {'card_css_class': 'card django-card',
                                                      'card_link_css_class': 'list-group-item cards-list-group-item',
                                                      'card_body_css_class': 'overflow-auto',
                                                      'card_body_css_style': 'height: calc(100vh - 150px);',
                                                      'enable_reorder': True,
                                                      'modal': False}},
                 'tree_selection': {'name': 'cards/standard/tree_selection.html',
                                    'context': {'card_css_class': 'card django-card',
                                                'card_body_css_class': 'card-body cards-list overflow-auto',
                                                'card_body_css_style': 'height: calc(100vh - 150px);',
                                                'tree_themes': json.dumps({'name': 'proton', 'responsive': True}),
                                                'tree_plugins': json.dumps(['wholerow'])}},
                 'blank': {'name': 'cards/standard/blank.html'},
                 'image_gallery': {'name': 'cards/standard/image_gallery.html',
                                   'context': {'card_css_class': 'card django-card',
                                               'card_body_css_class': 'card-body cards-list'}},
                 'tiles': {'name': 'cards/standard/tiles.html',
                           'context': {'card_css_class': 'card django-card',
                                       'card_body_css_class': 'card-body cards-list'}},
                 'banner_tiles': {'name': 'cards/standard/banner_tiles.html',
                                  'context': {'card_css_class': 'card django-card',
                                              'card_body_css_class': 'card-body cards-list'}},
                 'message': {'name': 'cards/standard/message.html',
                             'context': {'card_css_class': 'card django-card',
                                         'alert_css_class': 'alert-warning'}},
                 'linked_datatables': {'name': 'cards/standard/linked_datatables.html',
                                       'context': {'card_css_class': 'card django-card',
                                                   'card_body_css_class': 'card-body'}},
                 'accordion': {'name': 'cards/standard/accordion.html',
                               'context': {'card_css_class': 'card django-card',
                                           'card_body_css_class': 'card-body'}},
                 'panel_layout_card': {'name': 'cards/standard/html.html',
                                       'context': {'card_css_class': '',
                                                   'card_body_css_class': ''}},
                 'iframe': {'name': 'cards/standard/iframe.html',
                            'context': {'card_css_class': 'card django-card',
                                        'card_body_css_class': 'card-body p-0'}},
                 'treegrid': {'name': 'cards/standard/treegrid.html',
                              'context': {'card_css_class': 'card django-card',
                                          'card_body_css_class': 'card-body cards-list'}},
                 'rail': {'name': 'cards/standard/rail.html',
                          'context': {'card_css_class': 'card django-card',
                                      'card_body_css_class': 'card-body p-0'}}}

    ajax_commands = ['datatable']

    template_defaults = {CARD_TYPE_STANDARD: 'default',
                         CARD_TYPE_DATATABLE: 'datatable',
                         CARD_TYPE_ORDERED_DATATABLE: 'datatable',
                         CARD_TYPE_HTML: 'html',
                         CARD_TYPE_LIST_SELECTION: 'list_selection',
                         CARD_TYPE_CARD_GROUP: 'card_group',
                         CARD_TYPE_CARD_LAYOUT: 'card_layout',
                         CARD_TYPE_CARD_MESSAGE: 'message',
                         CARD_TYPE_LINKED_DATATABLES: 'linked_datatables',
                         CARD_TYPE_ACCORDION: 'accordion',
                         CARD_TYPE_PANEL_LAYOUT: 'panel_layout_card',
                         CARD_TYPE_IFRAME: 'iframe',
                         CARD_TYPE_TREEGRID: 'treegrid',
                         CARD_TYPE_RAIL: 'rail'}

    button_menu_type = 'button_group'
    tab_menu_type = 'tabs'
    default_empty_template = 'message'

    def __init__(self, request, code=None, view=None, details_object=None, title=None,
                 menu=None, tab_menu=None, sub_tab_menu=None, template_name=None, call_details_data=False,
                 group_type=CARD_TYPE_STANDARD, show_created_modified_dates=False,
                 footer=None, extra_card_context=None,
                 is_empty=False, empty_template_name=None, empty_message='N/A',
                 collapsed=None, hidden_if_blank_or_none=None, hidden_if_zero=None,
                 show_header=True, header_icon=None, header_css_class='',
                 ajax_reload=False, reload_interval=None,
                 searchable=False, exportable=False,
                 column_search=False,
                 border=None,
                 **kwargs):
        """
        Initializes a card instance used to render a block of content within a view.

        Cards are modular UI components that can display object details, tables, lists, HTML,
        or even act as layout containers for grouping and positioning other cards.

        Args:
            request (HttpRequest): The current request object, used for context resolution.
            code (str, optional): A unique identifier for the card (used as a lookup key).
            view (View, optional): The parent view instance that is generating the card.
            details_object (object, optional): The main data object to be displayed in the card.
            title (str, optional): The heading/title displayed on the card.
            menu (list, optional): Optional list of action menu items for the card.
            tab_menu (list, optional): Optional tab menu items for the card.
            sub_tab_menu (list, optional): A second, quieter row of tabs under ``tab_menu`` -- the
                pages under the top tab in view. Items or an HtmlMenu. Not drawn when it shows one
                tab or none as it renders, since one repeats the tab it sits under. Needs
                ``tab_menu``: without one this raises ``ValueError``.
            template_name (str, optional): Template to be used for rendering the card.
            call_details_data (bool, optional): Whether to invoke a method to populate dynamic data. Defaults to False.
            group_type (int, optional): Defines the visual and functional type of the card. Defaults to CARD_TYPE_STANDARD.
                Valid values include:
                    - CARD_TYPE_STANDARD (1): Default detail-style card
                    - CARD_TYPE_DATATABLE (2): A card containing a data table
                    - CARD_TYPE_ORDERED_DATATABLE (3): A card with a sortable/ordered table
                    - CARD_TYPE_HTML (4): A card with raw or rendered HTML content
                    - CARD_TYPE_LIST_SELECTION (5): A card showing a selectable list of entries
                    - CARD_TYPE_CARD_GROUP (6): A logical grouping of cards (e.g. tabbed or side-by-side)
                    - CARD_TYPE_CARD_LAYOUT (7): A container card that can hold child card groups
            show_created_modified_dates (bool, optional): If True, adds created/modified timestamps to the card. Defaults to False.
            footer (str, optional): Optional footer content to display at the bottom of the card.
            extra_card_context (dict, optional): Extra context passed to the card template.
            is_empty (bool, optional): Whether the card should be considered empty (e.g. for fallback rendering). Defaults to False.
            empty_template_name (str, optional): Template to use if the card is empty.
            empty_message (str, optional): Message to display when the card has no data. Defaults to 'N/A'.
            collapsed (bool, optional): If True, the card is initially collapsed.
            hidden_if_blank_or_none (list, optional): Field names to hide if their values are blank or None.
            hidden_if_zero (list, optional): Field names to hide if their values are zero.
            show_header (bool, optional): Whether to show the header / title of the card.
            border (str/bool, optional): Card chrome. ``None`` (or ``True``) keeps the
                default Bootstrap card border. ``'thin'`` draws a 1px hairline around the
                card. ``'none'`` (or ``False``) removes the border so the card can be
                just content — for
                example a row of icons with no box.
            **kwargs: Additional keyword arguments for custom behavior or extension.

        Notes:
            - Layout cards (CARD_TYPE_CARD_LAYOUT) support nesting of other cards via `add_child_card_group()`.
        """

        if code is None:
            if title is not None:
                code = slugify(title).replace('-', '_') + '_card'
            else:
                code = random_string()

        self.code = code
        self.view = view
        self.details_object = details_object
        self.request = request

        self.show_created_modified_dates = show_created_modified_dates
        self.footer = footer

        self.rows = []
        self._row_styles = {}
        self._default_row_styles = None
        # Text unless it says otherwise, as a row's value and label are (`escape_value`): a title
        # that is markup -- `format_html`, `mark_safe`, a rendered template or menu -- is marked
        # safe where it is made. The code above is slugified from the title as it was passed, so
        # escaping here does not turn 'R&D Details' into `ramp_d_details_card`.
        if title is not None:
            self.title = escape_value(title)
        else:
            self.title = None
        self.created_modified_dates = self.get_created_modified_dates(details_object=details_object)
        self.menu = self.as_menu(menu)
        tab_menu = self.as_menu(tab_menu, self.tab_menu_type)
        if tab_menu is not None and kwargs.pop('scrollable_tab_menu', False):
            tab_menu = ScrollableTabMenu(tab_menu)
        self.tab_menu = tab_menu
        self.call_details_data = call_details_data
        self.enable_collapse = collapsed is not None
        self.collapsed = collapsed
        self.hidden_if_blank_or_none = hidden_if_blank_or_none
        self.hidden_if_zero = hidden_if_zero
        self.show_header = show_header
        # Kept so a template or a caller can ask afterwards -- e.g. to start an empty card folded.
        # The flag also picks the empty template below, after which there is no other way to tell.
        self.is_empty = is_empty
        self.header_icon = header_icon
        self.header_css_class = header_css_class
        self.ajax_reload = ajax_reload
        self.reload_interval = reload_interval
        self.searchable = searchable
        self.exportable = exportable
        self.column_search = column_search
        self.border = normalize_card_border(border)
        # Set by the body-building methods whose markup needs cards.css -- add_tiles so far.
        # `border` asks for the stylesheet too, and is kept separate because it is a caller's
        # option rather than something a method turns on.
        self.requires_card_css = False

        sub_tab_menu = self.as_menu(sub_tab_menu, self.tab_menu_type)
        if sub_tab_menu is not None:
            if self.tab_menu is None:
                raise ValueError('sub_tab_menu is a row under tab_menu, and this card has no tab_menu')
            # Wrapped whatever it holds now: whether the row is drawn is decided as it renders.
            self.tab_menu = TabMenuWithSubRow(self.tab_menu, sub_tab_menu)
            self.requires_card_css = True  # the sub row's styling lives in cards.css

        if is_empty:
            self.group_type = CARD_TYPE_STANDARD
            self.extra_card_context = {'message': empty_message}
            if empty_template_name is None:
                self.template_name = self.default_empty_template
            else:
                self.template_name = empty_template_name
        else:
            self.extra_card_context = extra_card_context
            self.template_name = template_name
            self.group_type = group_type
        self.extra_card_info = {}
        self.add_extra_card_info(extra_info=self.extra_card_info, group_type=self.group_type, **kwargs)

        self.process_data()
        self.child_card_groups = []

    # noinspection PyMethodMayBeStatic
    def add_extra_card_info(self, extra_info, group_type, **kwargs):
        """
        Adds additional context or configuration to a card's extra info dictionary based on its group type.

        This method enriches the `extra_info` dictionary with data relevant to specific card types such as
        data tables or HTML blocks.

        Args:
            extra_info (dict): The dictionary to which extra card information will be added.
            group_type (int): The card type, used to determine what extra information is added.
                Supported values:
                    - CARD_TYPE_DATATABLE
                    - CARD_TYPE_ORDERED_DATATABLE
                    - CARD_TYPE_HTML
            **kwargs: Additional keyword arguments that provide data relevant to the given group type.
                - For data table cards:
                    - datatable_id (str): ID for the datatable (defaults to the card's code).
                    - datatable (object): The datatable instance or configuration.
                    - datatable_model (Model): The model backing the datatable, if any.
                    - setup_table (callable): A callable used to set up the datatable.
                    - order_field (str): Ordering field name for ordered datatables (defaults to 'order').
                - For HTML cards:
                    - html (str): The raw HTML content to render.

        Side Effects:
            - Mutates `extra_info` in-place by adding the appropriate keys for the given card type.
        """
        if group_type in (CARD_TYPE_DATATABLE, CARD_TYPE_ORDERED_DATATABLE):
            extra_info['datatable_id'] = kwargs.get('datatable_id', self.code)
            extra_info['datatable'] = kwargs.get('datatable')
            extra_info['datatable_model'] = kwargs.get('datatable_model')
            extra_info['setup_table'] = kwargs.get('setup_table')
            if group_type == CARD_TYPE_ORDERED_DATATABLE:
                extra_info['order_field'] = kwargs.get('order_field', 'order')
        elif group_type == CARD_TYPE_LINKED_DATATABLES:
            extra_info['datatables'] = kwargs.get('datatables', [])
        elif group_type == CARD_TYPE_RAIL:
            extra_info['panels'] = kwargs.get('panels', [])
            extra_info['height'] = kwargs.get('height') or '100%'
            extra_info['pane_titles'] = kwargs.get('pane_titles', True)
        elif group_type == CARD_TYPE_ACCORDION:
            extra_info['panels'] = kwargs.get('panels', [])
            extra_info['multi_open'] = kwargs.get('multi_open', False)
            extra_info['full_height'] = kwargs.get('full_height', False)
            extra_info['min_height'] = kwargs.get('min_height', '300px')
        elif group_type in (CARD_TYPE_HTML, CARD_TYPE_PANEL_LAYOUT):
            extra_info['html'] = kwargs.get('html')
        elif group_type == CARD_TYPE_IFRAME:
            extra_info['iframe_url'] = kwargs.get('iframe_url', '')
            extra_info['iframe_srcdoc'] = kwargs.get('iframe_srcdoc', '')
            extra_info['iframe_height'] = kwargs.get('iframe_height', '400px')
            extra_info['iframe_sandbox'] = kwargs.get('iframe_sandbox', 'allow-scripts allow-same-origin')
            extra_info['iframe_id'] = kwargs.get('iframe_id', '')
            extra_info['iframe_name'] = kwargs.get('iframe_name', '')
        elif group_type == CARD_TYPE_TREEGRID:
            extra_info['treegrid_data_url'] = kwargs.get('treegrid_data_url', '')
            extra_info['treegrid_data_mode'] = kwargs.get('treegrid_data_mode', 'ajax')
            extra_info['treegrid_static_data'] = kwargs.get('treegrid_static_data', [])
            extra_info['treegrid_columns'] = kwargs.get('treegrid_columns', [])
            extra_info['treegrid_read_only'] = kwargs.get('treegrid_read_only', True)
            extra_info['treegrid_height'] = kwargs.get('treegrid_height', '600px')
            extra_info['treegrid_indentation'] = kwargs.get('treegrid_indentation', 20)
            extra_info['treegrid_icon_map'] = kwargs.get('treegrid_icon_map', {})
            extra_info['treegrid_show_filter'] = kwargs.get('treegrid_show_filter', True)
            # treegrid_show_filter switches the search box and the Expand/Collapse All pair
            # together, as it always has. treegrid_show_search and
            # treegrid_show_expand_buttons split that switch for a card that wants one
            # without the other; left as None they follow treegrid_show_filter.
            show_search = kwargs.get('treegrid_show_search')
            if show_search is None:
                show_search = extra_info['treegrid_show_filter']
            extra_info['treegrid_show_search'] = show_search
            show_expand_buttons = kwargs.get('treegrid_show_expand_buttons')
            if show_expand_buttons is None:
                show_expand_buttons = extra_info['treegrid_show_filter']
            extra_info['treegrid_show_expand_buttons'] = show_expand_buttons
            extra_info['treegrid_auto_hide_expand_buttons'] = kwargs.get(
                'treegrid_auto_hide_expand_buttons', False)
            extra_info['treegrid_expand_all'] = kwargs.get('treegrid_expand_all', False)
            # Passed by add_treegrid_card since 1.4.x but never stored, so the template's
            # lookup silently resolved to '' and the filter never auto-expanded whatever the
            # caller asked for. Stored now, and defaulted off to match what grids have
            # actually been doing since then -- a caller who wants it says so.
            extra_info['treegrid_filter_auto_expand'] = kwargs.get('treegrid_filter_auto_expand', False)
            extra_info['treegrid_show_column_filters'] = kwargs.get('treegrid_show_column_filters', False)
            extra_info['treegrid_toolbar'] = kwargs.get('treegrid_toolbar', [])
            extra_info['treegrid_toolbar_after'] = kwargs.get('treegrid_toolbar_after', [])
            extra_info['treegrid_toolbar_end'] = kwargs.get('treegrid_toolbar_end', [])
            extra_info['treegrid_submit_label'] = kwargs.get('treegrid_submit_label', 'Submit Selected')
            extra_info['treegrid_header_rows'] = kwargs.get('treegrid_header_rows', [])
            extra_info['treegrid_node_column'] = kwargs.get('treegrid_node_column', 0)
            extra_info['treegrid_save_mode'] = kwargs.get('treegrid_save_mode', 'auto')
            extra_info['treegrid_checkbox'] = kwargs.get('treegrid_checkbox', False)
            extra_info['treegrid_checkbox_column'] = kwargs.get('treegrid_checkbox_column', 0)
            # The three things a checkbox grid renders alongside the ticks. All on, as they
            # always were; each can be left out by a card whose rows carry their own actions.
            extra_info['treegrid_show_select_buttons'] = kwargs.get('treegrid_show_select_buttons', True)
            extra_info['treegrid_show_submit_button'] = kwargs.get('treegrid_show_submit_button', True)
            extra_info['treegrid_show_select_count'] = kwargs.get('treegrid_show_select_count', True)
            extra_info['treegrid_context_menu'] = kwargs.get('treegrid_context_menu', [])
            extra_info['treegrid_context_menu_json'] = json_for_script(
                [i for i in extra_info['treegrid_context_menu'] if isinstance(i, dict)])
            extra_info['treegrid_context_menu_html'] = kwargs.get('treegrid_context_menu_html', '')
            extra_info['treegrid_resizable'] = kwargs.get('treegrid_resizable', False)
            extra_info['treegrid_pagination'] = kwargs.get('treegrid_pagination', False)
            extra_info['treegrid_page_size'] = kwargs.get('treegrid_page_size', 50)
            extra_info['treegrid_js_filters'] = kwargs.get('treegrid_js_filters', [])
            extra_info['treegrid_current_node'] = kwargs.get('treegrid_current_node', '')

            sortable = kwargs.get('treegrid_sortable', False)
            drag_drop = kwargs.get('treegrid_drag_drop', False)
            if sortable and drag_drop:
                raise Exception('treegrid_sortable and treegrid_drag_drop cannot be enabled at the same time')
            extra_info['treegrid_sortable'] = sortable
            extra_info['treegrid_drag_drop'] = drag_drop

            extra_info['treegrid_form_field'] = kwargs.get('treegrid_form_field', '')
            extra_info['treegrid_row_click'] = kwargs.get('treegrid_row_click', '')
            extra_info['treegrid_default_selected'] = kwargs.get('treegrid_default_selected', [])
            extra_info['treegrid_drag_cross_level'] = kwargs.get('treegrid_drag_cross_level', False)
            extra_info['treegrid_nowrap'] = kwargs.get('treegrid_nowrap', False)
            # Pre-serialise for template JS
            extra_info['treegrid_icon_map_json'] = json_for_script(extra_info['treegrid_icon_map'])
            extra_info['treegrid_columns_json'] = json_for_script(extra_info['treegrid_columns'])
            extra_info['treegrid_toolbar_json'] = json_for_script(extra_info['treegrid_toolbar'])
            extra_info['treegrid_static_data_json'] = json_for_script(extra_info['treegrid_static_data'])
            extra_info['treegrid_js_filters_json'] = json_for_script(extra_info['treegrid_js_filters'])
            extra_info['treegrid_default_selected_json'] = json_for_script(extra_info['treegrid_default_selected'] or [])
            extra_info['treegrid_borderless'] = kwargs.get('treegrid_borderless', False)
            # 600px unless given, and a treegrid placed in a panel region or tab with none given
            # takes 100% instead (panel_layout._fill_region_width), so a narrow region does not
            # scroll the grid sideways under its splitter. A width given is kept everywhere, ''
            # (no floor at all) included. The value is always a width, so a project's own copy of
            # the template, or code reading it, never meets an unset one.
            given = kwargs.get('treegrid_min_width')
            extra_info['treegrid_min_width'] = '600px' if given is None else given
            extra_info['treegrid_min_width_given'] = given is not None
            # 'cell' lights the cell under the pointer, the cue for a grid edited in place; 'row'
            # lights the row, for one read a row at a time -- an editable cell in it (it carries
            # the pencil) keeps the cell cue as well. A grid that names neither takes the project's
            # DJANGO_CARDS_TREEGRID_HOVER, and 'cell' without one.
            hover = kwargs.get('treegrid_hover')
            if not hover:
                hover = getattr(settings, 'DJANGO_CARDS_TREEGRID_HOVER', None) or 'cell'
                if hover not in ('cell', 'row'):
                    raise ValueError(f"DJANGO_CARDS_TREEGRID_HOVER is 'cell' or 'row'; got {hover!r}")
            elif hover not in ('cell', 'row'):
                raise ValueError(f"treegrid_hover is 'cell' or 'row'; got {hover!r}")
            extra_info['treegrid_hover'] = hover

    def add_boolean_entry(self, value, label=None, hidden=False, html_override=None,
                          entry_css_class=None, css_class=None,
                          menu=None, default_if=None, value_type=None, row_style=None, **kwargs):
        """
        Adds a boolean-style entry to the card, rendered as a green checkmark or red cross icon.

        This method is typically not called directly. It is invoked internally by `add_entry` either:
          - when `value_type='boolean'` is explicitly set, or
          - when the value is detected to be a boolean via `isinstance(value, bool)`.

        Args:
            value (bool): The boolean value to display. Renders a green check icon if True, red cross if False.
            label (str, optional): The label to display alongside the icon.
            hidden (bool, optional): If True, the entry is not shown.
            html_override (str or HtmlElement, optional): Custom HTML override for full value rendering.
            entry_css_class (str, optional): CSS class for the value/content area.
            css_class (str, optional): CSS class for the row container.
            menu (list, optional): Optional action menu items for the entry.
            default_if (callable, optional): Optional function to determine if default text should be used.
            value_type (str, optional): Rendering hint (usually 'boolean') passed from higher-level `add_entry`.
            row_style (str, optional): Named row style for custom layout, if defined.
            **kwargs: Additional keyword arguments for rendering or substitution in styled rows.

        Returns:
            dict: A dictionary representing the entry, suitable for appending to a card row.

        Example:
            # Usually called indirectly via add_entry:
            card.add_entry(label='Is Active?', value=True)
            card.add_entry(label='Confirmed', value=False, value_type='boolean')
            """
        if value:
            entry = self._add_entry_internal(value=mark_safe('<i class="fas fa-check" style="color:green;"></i>'),
                                             label=label,
                                             hidden=hidden,
                                             html_override=html_override,
                                             entry_css_class=entry_css_class,
                                             css_class=css_class,
                                             menu=menu,
                                             default_if=default_if,
                                             value_type=value_type,
                                             row_style=row_style,
                                             **kwargs)
        else:
            entry = self._add_entry_internal(value=mark_safe('<i class="fas fa-times" style="color:red;"></i>'),
                                             label=label,
                                             hidden=hidden,
                                             html_override=html_override,
                                             entry_css_class=entry_css_class,
                                             css_class=css_class,
                                             menu=menu,
                                             default_if=default_if,
                                             value_type=value_type,
                                             row_style=row_style,
                                             **kwargs)
        return entry

    def add_date_entry(self, value, label=None, hidden=False, html_override=None,
                       entry_css_class=None, css_class=None, menu=None, default_if=None,
                       value_type=None, row_style=None, **kwargs):
        """
        Adds a date-style entry to the card, formatted as 'dd/mm/yy'.

        This method is normally called internally by `add_entry`, either:
          - when `value_type='date'` is explicitly provided, or
          - when the value is identified as a `datetime.date` instance via `isinstance`.

        Args:
            value (datetime.date or datetime.datetime): The date to display.
            label (str, optional): Label to display alongside the date.
            hidden (bool, optional): If True, the entry is not shown.
            html_override (str or HtmlElement, optional): Custom HTML to override the value display.
            entry_css_class (str, optional): CSS class for the value/content span or div.
            css_class (str, optional): CSS class for the row container.
            menu (list, optional): Optional list of menu items or actions for this entry.
            default_if (callable, optional): Function to determine if the default should be shown.
            value_type (str, optional): Rendering hint (e.g., 'date') passed from `add_entry`.
            row_style (str, optional): Optional row style to apply to this entry.
            **kwargs: Additional arguments for layout, styling, or context substitution.

        Returns:
            dict: The generated entry dictionary, suitable for inclusion in a card row.

        Example:
            # Typically called via add_entry:
            card.add_entry(label='Created On', value=obj.created)
            card.add_entry(label='Expires', value=date(2024, 12, 31), value_type='date')
        """
        new_value = value.strftime('%d/%m/%y')
        return self._add_entry_internal(value=new_value,
                                        label=label,
                                        hidden=hidden,
                                        html_override=html_override,
                                        entry_css_class=entry_css_class,
                                        css_class=css_class,
                                        menu=menu,
                                        default_if=default_if,
                                        value_type=value_type,
                                        row_style=row_style,
                                        **kwargs)

    def add_row(self, *args, extra_row_kwargs=None):
        """
        Adds a row to the card, containing one or more field entries.

        Each argument can be:
          - A string: treated as a field name (auto-fetched from `details_object`).
          - A dict: passed as keyword arguments to `_add_entry_internal()`.

        The method supports both single-entry and multi-entry rows:
          - If only one entry is provided, a standard row is added.
          - If multiple entries are provided, the row is styled using Bootstrap column classes
            (`col-sm-6`, `col-sm-4`, etc.) unless explicitly overridden via `entry_css_class`.

        Args:
            *args: Field names or entry definition dictionaries.
            extra_row_kwargs (dict, optional): Additional keyword arguments applied to each entry.

        Side Effects:
            - Appends a structured row dictionary to `self.rows`.

        Example:
            card.add_row('first_name', 'last_name')

            card.add_row(
                {'field': 'email', 'label': 'Email Address'},
                {'field': 'phone', 'label': 'Phone Number'},
                extra_row_kwargs={'css_class': 'text-muted'}
            )
        """
        _refuse_if_stack(self)
        if extra_row_kwargs is None:
            extra_row_kwargs = {}
        entries = []
        for arg in args:
            if isinstance(arg, str):
                entry = self._add_entry_internal(field=arg, **extra_row_kwargs)
            else:
                entry = self._add_entry_internal(**arg, **extra_row_kwargs)
            if entry is not None:
                entries.append(entry)

        if (entry_len := len(entries)) > 0:
            if entry_len == 1:
                row = {'type': 'standard', 'entries': entries}
            else:
                css_types = {2: 'col-sm-6', 3: 'col-sm-4', 4: 'col-sm-3'}
                entry_css_class = css_types.get(entry_len, 'col-sm-6')

                for entry in entries:
                    if entry.get('entry_css_class') is None:
                        entry['entry_css_class'] = entry_css_class

                row = {'type': 'multiple', 'entries': entries}
            self.rows.append(row)

    def add_entry(self, value=None, field=None, label=None, entry_css_class=None, css_class=None,
                  default='N/A', link=None, hidden=False, hidden_if_blank_or_none=None, hidden_if_zero=None,
                  html_override=None, value_method=None, value_type=None, default_if=None, row_style=None,
                  tooltip=None, value_link=None, css_class_method=None,
                  badge=None, icon=None, copy_to_clipboard=False, truncate=None,
                  prefix=None, suffix=None, placeholder=None, status_dot=None,
                  progress_bar=None, image=None, timestamp=False,
                  help_text=None, boolean_icon=False, popover=None, separator=False,
                  number_format=None, rating=None,
                  show_if=None, auto_link=False, sparkline=False, old_value=None,
                  **kwargs):
        """
        Adds a single entry (label/value pair) to the card as a new row.

        Entries can be simple strings, resolved fields from an object, or complex structures using a named
        `row_style` with HTML elements for fine-grained layout.

        A value and a label are text: they are escaped when the row is drawn, whether they were
        passed in or read off `details_object`, unless they are marked safe (``mark_safe``,
        ``format_html``, a rendered template). Markup meant to show as markup has to be marked
        safe where it is made. `html_override`, a row style and `merge_string` are markup, and
        the value put into them is escaped the same way.

        Args:
            value (any, optional): The value to display. Can be a string, number, dict (for `row_style`), or None.
                Escaped unless it is marked safe, and so is a value read from `field`.
            field (str, optional): Field name to auto-fetch value from `details_object` if `value` is not provided.
            label (str, optional): Label to display alongside the value. Escaped unless it is marked safe.
            entry_css_class (str, optional): CSS class for the value span/div.
            css_class (str, optional): CSS class for the value heading (standard template).
            row_css_class (str, optional): CSS class for the row itself. In the table template
                this lands on the ``<tr>``, so a line can be highlighted with e.g.
                ``row_css_class='table-warning'``.
            default (str, optional): Default text to display if the value is None or empty. Defaults to 'N/A'.
            link (str or callable, optional): URL or link generator for making the value a hyperlink.
            hidden (bool, optional): If True, the entry is not shown.
            hidden_if_blank_or_none (bool, optional): If True, hides the entry if the value is blank or None.
            hidden_if_zero (bool, optional): If True, hides the entry if the value is 0.
            html_override (str, optional): Markup drawn in place of the value, with `%1%` standing for the
                value. The markup is used as it is; the value put into it is escaped unless it is marked safe.
            value_method (str or callable, optional): A method or method name to compute the value dynamically.
            value_type (str, optional): Optional rendering hint (e.g., 'currency', 'boolean', etc.).
            default_if (callable, optional): A function to conditionally apply the default.
            row_style (str, optional): A named layout style (defined via `add_row_style`) that replaces default rendering.
            **kwargs: Additional named parameters used for row style substitution or link construction.

        Side Effects:
            - Appends a new row containing this entry to `self.rows`.

        Example:
            card = self.add_card(title='Row Style Examples no DB')

            card.add_row_style('test', html=HtmlDiv([
                HtmlElement('span', contents=[HtmlElement('h4', contents='{label}')]),
                HtmlElement('span', contents='{value}')
            ]))

            card.add_entry(value='Row Style line', label='Styled Entry', row_style='test')

            card.add_entry(
                value={'v1': 'foo', 'v2': 'bar'},
                label='Multi-value',
                row_style='multi_value'
            )
        """

        entry = self._add_entry_internal(value=value,
                                         field=field,
                                         label=label,
                                         entry_css_class=entry_css_class,
                                         css_class=css_class,
                                         default=default,
                                         link=link,
                                         hidden=hidden,
                                         hidden_if_blank_or_none=hidden_if_blank_or_none,
                                         hidden_if_zero=hidden_if_zero,
                                         html_override=html_override,
                                         value_method=value_method,
                                         value_type=value_type,
                                         default_if=default_if,
                                         row_style=row_style,
                                         tooltip=tooltip,
                                         value_link=value_link,
                                         css_class_method=css_class_method,
                                         badge=badge,
                                         icon=icon,
                                         copy_to_clipboard=copy_to_clipboard,
                                         truncate=truncate,
                                         prefix=prefix,
                                         suffix=suffix,
                                         placeholder=placeholder,
                                         status_dot=status_dot,
                                         progress_bar=progress_bar,
                                         image=image,
                                         timestamp=timestamp,
                                         help_text=help_text,
                                         boolean_icon=boolean_icon,
                                         popover=popover,
                                         separator=separator,
                                         number_format=number_format,
                                         rating=rating,
                                         show_if=show_if,
                                         auto_link=auto_link,
                                         sparkline=sparkline,
                                         old_value=old_value,
                                         **kwargs)
        if entry is not None:
            self.rows.append({'type': 'standard', 'entries': [entry]})

    def add_html_entry(self, template_name, context=None, **kwargs):
        """
        Renders a template to HTML and adds it as a custom HTML row in the card.

        This method allows full control over the row layout using a Django template. Context variables
        from both `context` and `**kwargs` are merged and passed to the template.

        Args:
            template_name (str): The path to the Django template to render.
            context (dict, optional): Context dictionary to pass to the template.
            **kwargs: Additional context variables, and optional extra keys included in the final row dict.

        Side Effects:
            - Appends a row to `self.rows` with type `'html'` and rendered HTML content.

        Example:
            card.add_html_entry(
                template_name='cards/custom_row.html',
                context={'title': 'Custom Content'},
                css_class='my-custom-row'
            )
        """
        _refuse_if_stack(self)
        if context is None:
            context = {}
        context = {**context, **kwargs}
        html = render_to_string(template_name=template_name, context=context)
        self.rows.append({'type': 'html', 'html': html, **kwargs})

    def add_html_string_entry(self, html, exclude_td=True, **kwargs):
        _refuse_if_stack(self)
        if isinstance(html, str):
            rendered = html
        elif callable(getattr(html, "render", None)):
            rendered = html.render()
        else:
            rendered = "html must be a string or an object with a callable 'render' method"

        self.rows.append({'type': 'html', 'html': rendered, 'exclude_td': exclude_td, **kwargs})

    def add_heading(self, title, note=None):
        """Add a small heading row that starts a group of the rows after it.

        Example:
            card.add_heading('Activity', note='65 logins in 90 days')
            card.add_row('last_login', 'logins')

        Args:
            title (str): The heading. Escaped unless marked safe.
            note (str, optional): A short aside at the heading's right end, such as a count.
                Escaped unless marked safe.

        Returns:
            CardBase: The card, so calls can be chained.
        """
        _refuse_if_stack(self)
        if title is None:
            raise ValueError('add_heading() needs a title')
        self.rows.append({'type': 'heading', 'title': title, 'note': note})
        self.requires_card_css = True
        return self

    def add_facts(self, *columns, extra_row_kwargs=None):
        """Add a row of fact columns: each a small heading over a stack of label-over-value entries.

        Unlike :meth:`add_row`, which lays entries side by side, this fills each column top to
        bottom, so the columns can hold different numbers of entries. The columns share the
        row's width and wrap onto more lines when it is narrow.

        Example:
            card.add_facts(
                {'title': 'Status', 'entries': [
                    {'label': 'State', 'value': 'Confirmed', 'badge': 'bg-success'},
                    'stage',
                ]},
                {'title': 'Sell', 'lead': {'value': '£5,800.00'}, 'entries': [
                    {'label': 'Inc tax', 'value': '£6,960.00'},
                ]},
                {'title': 'Team', 'entries': [
                    {'label': 'Salesman', 'field': 'salesman', 'default': 'Not set', 'menu': edit_menu},
                ]},
            )

        Args:
            *columns: One dict per column:

                - ``title`` (str, optional): the column's heading. Escaped unless marked safe.
                - ``lead`` (str or dict, optional): one value drawn large under the heading, with
                  no label -- a total, a price. A dict takes the entry options.
                - ``entries`` (list): the column's entries, top to bottom. Each is a field name or
                  a dict of :meth:`add_entry` options, as in :meth:`add_row`; an entry that is
                  hidden is left out.
                - ``note`` (str, optional): a short line under the lead -- what the number counts
                  ("lessons done this week"). Escaped unless marked safe.
                - ``icon`` (str, optional): an icon class, drawn large beside the column, so a
                  number reads as a figure: a flame by "4 lessons".
                - ``ring`` (int, optional): a percentage, drawn as a progress ring beside the
                  column in the icon's place; 0 to 100, anything outside is held to it.
                - ``url`` (str, optional): the whole column is a link there. Its entries then
                  cannot carry a ``link``, ``value_link``, ``menu`` or ``copy_to_clipboard`` of
                  their own -- a link inside a link ends it early -- and doing so raises.
                - ``css_class`` (str, optional): classes added to the column, for a tone of the
                  caller's own.

            extra_row_kwargs (dict, optional): Options applied to every entry.

        Returns:
            CardBase: The card, so calls can be chained.
        """
        _refuse_if_stack(self)
        extra_row_kwargs = extra_row_kwargs or {}

        def entry(spec, css_class):
            if isinstance(spec, str):
                spec = {'field': spec}
            elif not isinstance(spec, dict):
                raise ValueError(f'A fact is a field name or a dict of entry options, not {spec!r}')
            # A card's default row style is for its rows: a fact keeps the fact layout, unless
            # it names a row style of its own.
            default_row_style, self._default_row_styles = self._default_row_styles, None
            try:
                built = self._add_entry_internal(**{**extra_row_kwargs, **spec})
            finally:
                self._default_row_styles = default_row_style
            if built is not None:
                # added to, not replaced: the fact's class carries its layout
                built['entry_css_class'] = ' '.join(filter(None, (css_class, built.get('entry_css_class'))))
            return built

        built_columns = []
        for column in columns:
            if not isinstance(column, dict):
                raise ValueError(f'add_facts takes one dict per column, not {column!r}')
            entries = column.get('entries') or []
            if not isinstance(entries, (list, tuple)):
                raise ValueError(f"A fact column's entries are a list, not {entries!r}")
            lead = column.get('lead')
            if lead is not None and not isinstance(lead, dict):
                lead = {'value': lead}
            built = [entry(lead, 'django-card__fact django-card__fact--lead')] if lead is not None else []
            built += [entry(spec, 'django-card__fact') for spec in entries]
            if lead is None and not entries and not column.get('title'):
                raise ValueError('A fact column needs a lead, entries or a title: an icon, a ring or a note '
                                 f'beside nothing draws nothing, in {column!r}')
            built = [e for e in built if e is not None]
            if not built and not column.get('title'):
                continue  # every entry hidden: a figure or a note alone would be a column of nothing
            url = column.get('url')
            if url:
                # The column is an <a>, and a link, a menu, a button or a popover inside one ends it early in
                # the browser, or takes a press meant for it. Asked of what the caller gave (an empty menu is no
                # menu) and of the markup an entry was drawn with (html_override, a row style).
                specs = [lead, *entries]
                given = [{**extra_row_kwargs, **spec} for spec in specs if isinstance(spec, dict)]
                # Only markup can make an element: plain text is escaped when it is drawn, so 'Margin <a third'
                # is safe and allowed. A row style's html is always markup.
                markup = [e.get('row_style_html') for e in built]
                markup += [value for e in built for value in (e.get('html'), e.get('label'), e.get('help_text'))
                           if isinstance(value, SafeData)]
                markup += [value for value in (column.get('title'), column.get('note')) if isinstance(value, SafeData)]
                if any(spec.get(key) for spec in given for key in _LINKING_ENTRY_OPTIONS) or any(
                        _LINKING_MARKUP.search(str(value)) for value in markup if value):
                    raise ValueError('A fact column with a url is one link: its entries cannot carry a link, '
                                     'value_link, menu, copy_to_clipboard, auto_link, popover or markup with a '
                                     'link or a button of their own')
            ring = column.get('ring')
            if isinstance(ring, (bool, bytes)):
                raise ValueError(f"A fact column's ring is a percentage, 0 to 100, not {ring!r}")
            if ring is not None:
                try:
                    share = float(ring)
                    if not math.isfinite(share):
                        raise ValueError
                    # Down, so the ring is full only when the work is: 99.5% is not done.
                    ring = 100 if share >= 100 else max(0, math.floor(share))
                except (TypeError, ValueError, OverflowError):
                    raise ValueError(f"A fact column's ring is a percentage, 0 to 100, not {ring!r}") from None
            # 'multiple' keeps _entry.html from wrapping each entry in a list-group item.
            built_columns.append({'type': 'multiple', 'title': column.get('title'), 'entries': built,
                                  'note': _shown(column.get('note')), 'icon': column.get('icon'), 'ring': ring,
                                  'url': url, 'css_class': column.get('css_class')})
        if built_columns:  # as add_row() with nothing to show adds no row
            self.rows.append({'type': 'facts', 'columns': built_columns})
            self.requires_card_css = True
        return self

    def add_feed(self, items, title=None, aside=None, link_label=None, link_url=None, empty_title=None,
                 empty_text=None):
        """Add an activity feed: rows on a rail of dots, newest first or however ``items`` come.

        Example:
            card.add_feed(
                [FeedItem('Bob Freeman became a qualified Estimator', when='10 Nov 2026', avatar='BF')],
                title='Recently qualified in your company',
                empty_title='Nobody yet', empty_text='The first to qualify is shown here.',
            )

        Args:
            items (list): :class:`FeedItem` rows, or dicts of their fields.
            title (str, optional): A heading over the feed. Escaped unless marked safe.
            aside (str, optional): A short line at the heading's end -- "50 of 300 · newest first".
            link_label (str, optional): A link after the aside, to the rest ("all in Events").
            link_url (str, optional): Where it goes. Needed with ``link_label``.
            empty_title (str, optional): Shown in bold when there are no rows.
            empty_text (str, optional): Shown after it.

        Returns:
            CardBase: The card, so calls can be chained.
        """
        _refuse_if_stack(self)
        if isinstance(items, (FeedItem, dict)):  # one row, not in a list
            items = [items]
        title, aside = _shown(title), _shown(aside)
        built = []
        for item in items or []:
            if isinstance(item, dict):
                item = FeedItem(**item)
            elif not isinstance(item, FeedItem):
                raise TypeError(f'A feed row is a FeedItem or a dict of its fields, not {type(item).__name__}')
            built.append(item)
        if link_label and not link_url:
            raise ValueError('add_feed: a link_label needs a link_url')
        if not (built or title or aside or link_label or empty_title or empty_text):
            return self  # as add_facts() with nothing to show adds no row
        self.rows.append({'type': 'feed', 'items': built, 'title': title, 'aside': aside, 'link_label': link_label,
                          'link_url': link_url, 'empty_title': empty_title, 'empty_text': empty_text})
        self.requires_card_css = True
        return self

    def add_row_style(self, name, html, is_default=False):
        """
        Defines a named row style for custom rendering of card entries.

        A row style allows you to fully control the HTML layout of an entry by using placeholders such as
        `{label}`, `{value}`, or custom keys (e.g., `{test}`, `{value[v1]}`) that can be substituted at render time.

        The style is markup and is used as it is, so it must not have data written into it: put the data in a
        placeholder instead. What fills a placeholder is escaped unless it is marked safe, and so is anything
        looked up on it (`{value[v1]}`).

        Args:
            name (str): The name of the style, used to reference this layout in `add_entry(row_style=...)`.
            html (str or HtmlElement): A string of HTML or an HtmlElement object with placeholders for substitution.
            is_default (bool, optional): If True, this style becomes the default for all subsequent entries.

        Side Effects:
            - Registers the style in `self._row_styles` under the given `name`.
            - Optionally updates `self._default_row_styles` if `is_default` is True.

        Example:
            card = self.add_card(title='Row Style Example')

            card.add_row_style('test', html=HtmlDiv([
                HtmlElement('span', contents=[
                    HtmlElement('h4', contents='{label}')
                ]),
                HtmlElement('span', contents='{value}')
            ]))

            card.add_entry(label='Custom Row', value='Styled Entry', row_style='test')
        """
        if not isinstance(html, str) and hasattr(html, 'render'):
            html = html.render()
        self._row_styles[name] = html
        if is_default:
            self._default_row_styles = name

    def set_default_style(self, name=None):
        """
        Sets the default row style to be used for entries that do not explicitly specify one.

        Args:
            name (str, optional): The name of the row style to set as default. Must exist in `self._row_styles`.

        Side Effects:
            - Updates `self._default_row_styles` to the given style name if it exists.
        """
        if name in self._row_styles:
            self._default_row_styles = name

    def get_field_value(self, value, field, label):
        """
        Internal method to resolve a field value, label, and field type from a given object.

        This is primarily used by `add_entry()` and related methods when `field` is specified but `value` is not.
        It handles:
          - Field traversal via double-underscore paths (e.g. `user__email`)
          - Multi-field tuples/lists
          - Field display methods (e.g. `get_status_display`)
          - Django model field type extraction via `_meta.get_field()`
          - Label fallback using `label_from_field()`

        Args:
            value (any): A pre-resolved value (if already known). If None, will attempt to resolve from `field`.
            field (str or list/tuple of str): The field name or path to resolve from `self.details_object`.
            label (str or None): Optional label. If not provided, one will be generated from the field name.

        Returns:
            tuple:
                value (any): The resolved value (or list of values if `field` is a list/tuple).
                label (str or None): A label for display purposes.
                field_type (Field or list of Field or None): The Django model field type(s), if available.

        Notes:
            - Normally called internally by entry rendering logic.
            - Uses `getattr()` for dynamic resolution and supports method calls (e.g. display methods).
            - Handles missing attributes and non-field values gracefully.
        """
        field_type = None
        if value is None and field is not None:
            if isinstance(field, (list, tuple)):
                values = []
                field_type = []
                for _field in field:
                    _value, _label, _field_type = self.get_field_value(value=None, field=_field, label=label)
                    if not label:
                        label = _label
                    values.append(_value)
                    field_type.append(_field_type)
                value = values
            else:
                details_object = self.details_object
                if details_object is not None:
                    value = details_object
                    old_value = None
                    parts = field.split('__')
                    try:
                        for part in parts:
                            old_value = value
                            value = getattr(value, part)
                    except AttributeError:
                        value = None

                    if old_value is not None and len(parts) > 0:
                        try:
                            field_type = old_value._meta.get_field(parts[-1])
                        except FieldDoesNotExist:
                            field_type = None
                        try:
                            value = getattr(old_value, f'get_{parts[-1]}_display')
                        except AttributeError:
                            pass
                    if not hasattr(value, 'through') and callable(value):
                        value = value()

                    if label is None:
                        label = self.label_from_field(field=field, field_type=field_type)
        return value, label, field_type

    def _add_many_to_many_field(self, label, query, query_filter=None, m2m_field=None,
                                html_barge=None, default='N/A', html_override=None,
                                entry_css_class=None, css_class=None, menu=None,
                                default_if=None, value_type=None, row_style=None, **kwargs):
        """
        Internal method for rendering many-to-many or reverse-related objects as an HTML badge list.

        This method is normally called indirectly by `add_entry()` when the value is a Django `ManyToManyManager`
        or reverse relation (i.e. when `hasattr(value, 'through')` is True). It outputs a row displaying each related
        object as a styled badge.

        Args:
            label (str): The label to display for the row.
            query (QuerySet or RelatedManager): The related manager to query related objects.
            query_filter (dict, optional): Optional filter applied to the query results.
            m2m_field (str or callable, optional): Name of an attribute or method on each related object to
                                       display, or a callable given each related object that returns what to
                                       display (for a name worked out for the whole set at once). An object the
                                       callable returns None for gets no badge, as one without the named
                                       attribute gets none; with no badge left, the row shows `default`. If not
                                       set, the related object is stringified.
            html_barge (str, optional): HTML snippet for wrapping each item (default is a Bootstrap badge).
                                        Use `%1%` as a placeholder for the rendered value. The
                                        snippet is markup; the value put in it is escaped unless
                                        it is marked safe.
            default (str, optional): Fallback text if the relation is empty. Defaults to `'N/A'`.
            html_override (str, optional): Full HTML override for the entire value cell.
            entry_css_class (str, optional): CSS class for the value cell.
            css_class (str, optional): CSS class for the row container.
            menu (list, optional): Optional action menu for the row.
            default_if (callable, optional): Callable to determine if the default should be applied.
            value_type (str, optional): Optional rendering hint (`'m2m'`).
            row_style (str, optional): Optional named row style for layout customization.
            **kwargs: Any additional arguments passed through to `_add_entry_internal()`.

        Returns:
            dict: An entry dictionary suitable for adding to the card's row structure.

        Example (automatic via add_entry):
            card.add_entry(
                label='Assigned Tags',
                value=obj.tags,  # a ManyToMany manager or reverse relation
                m2m_field='name',  # optional: field or method to display
                value_type='m2m'  # optional: explicitly mark this as a many-to-many value
            )
        """

        if html_barge is None:
            # Spelled for this request's Bootstrap pack: the pill and the colour are named
            # differently in 4 and 5, and this is markup built in Python rather than in a
            # pack template. See cards.packs.
            html_barge = f'<span class="small {pack_class("m2m_badge", self.request)}"> %1% </span> '

        if query_filter is None:
            results = query.all()
        else:
            results = query.filter(**query_filter)
        html = ''
        for result in results:
            if m2m_field is None:
                value = result
                html += html_barge.replace('%1%', escape_value(value))
            elif callable(m2m_field):
                value = m2m_field(result)
                if value is not None:
                    html += html_barge.replace('%1%', escape_value(value))
            else:
                if hasattr(result, m2m_field):
                    value = getattr(result, m2m_field)
                    if callable(value):
                        value = value()
                    html += html_barge.replace('%1%', escape_value(value))
        html = mark_safe(html)

        return self._add_entry_internal(label=label,
                                        value=html,
                                        default=default,
                                        html_override=html_override,
                                        entry_css_class=entry_css_class,
                                        css_class=css_class,
                                        menu=menu,
                                        default_if=default_if,
                                        value_type=value_type,
                                        row_style=row_style,
                                        **kwargs)

    def _add_entry_internal(self, value=None, field=None, label=None, default='N/A', link=None,
                            hidden=False, hidden_if_blank_or_none=None, hidden_if_zero=None, html_override=None,
                            value_method=None, value_type=None,
                            entry_css_class=None, css_class=None, row_css_class=None, menu=None,
                            default_if=None, row_style=None,
                            tooltip=None, value_link=None, css_class_method=None,
                            badge=None, icon=None, copy_to_clipboard=False, truncate=None,
                            prefix=None, suffix=None, placeholder=None, status_dot=None,
                            progress_bar=None, image=None, timestamp=False,
                            help_text=None, boolean_icon=False, popover=None, separator=False,
                            number_format=None, rating=None,
                            show_if=None, auto_link=False, sparkline=False, old_value=None,
                            **kwargs):
        """
        Internal method for creating a fully-resolved entry dictionary used in card rows.

        This is the central rendering engine behind `add_entry()` and related helpers. It handles:
          - Value and label resolution from a field (via `get_field_value`)
          - Conditional hiding (empty, zero, or flagged as hidden)
          - Type-based dispatch to boolean, date, or many-to-many renderers
          - Formatting logic (custom value methods, HTML overrides, merging)
          - Custom row styling via defined `row_style` templates
          - Optional link and menu rendering

        Args:
            value (any, optional): Direct value to display. If None, `field` will be used to resolve it.
            field (str, optional): Field name/path to resolve from `details_object` if value is not given.
            label (str, optional): Label to show next to the value. If None, will be inferred from `field`.
            default (str, optional): Fallback value if the resolved value is None or empty. Defaults to 'N/A'.
            link (str or callable, optional): Optional link to wrap the value.
            hidden (bool, optional): If True, the entry is skipped entirely.
            hidden_if_blank_or_none (bool, optional): If True, hides the entry when value is None or empty.
            hidden_if_zero (bool, optional): If True, hides the entry when value is 0.
            html_override (str, optional): Template HTML to use instead of the value. Use `%1%` as placeholder.
                The value put in it is escaped unless it is marked safe.
            value_method (callable, optional): Function to transform the value before rendering.
            value_type (str, optional): Optional rendering hint (e.g., 'boolean', 'currency', 'm2m').
            entry_css_class (str, optional): CSS class for the value cell.
            css_class (str, optional): CSS class for the overall row container.
            menu (list, optional): A list of menu items (converted to `HtmlMenu` if present).
            default_if (callable, optional): Function to determine if the default value should be used.
            row_style (str, optional): Named row style to use for custom layout rendering.
            **kwargs: Additional arguments used for formatting, merging, or row style substitution.

        Returns:
            dict or None:
                A fully constructed entry dictionary if visible and valid; None if skipped due to visibility rules.

        Example (indirect):
            Called automatically by:
                - `add_entry()`
                - `add_row()`
                - `add_rows()`
                - Any value auto-dispatching logic

        Notes:
            - This method supports merging multiple values (e.g., list or tuple) into a single string using `merge=True`.
            - Row styles can be defined using `add_row_style()` and referenced by name here.
        """
        _refuse_if_stack(self)

        value, label, field_type = self.get_field_value(value=value, field=field, label=label)

        if hidden_if_blank_or_none is None:
            hidden_if_blank_or_none = self.hidden_if_blank_or_none

        if hidden_if_zero is None:
            hidden_if_zero = self.hidden_if_zero

        if hidden or (hidden_if_blank_or_none and (value is None or value == '') or
                      (hidden_if_zero and isinstance(value, (float, int)) and value == 0)):
            return None

        if show_if is not None and callable(show_if):
            if self.details_object is not None and not show_if(self.details_object):
                return None

        if isinstance(value, bool):
            return self.add_boolean_entry(value=value,
                                          label=label,
                                          hidden=hidden,
                                          html_override=html_override,
                                          entry_css_class=entry_css_class,
                                          css_class=entry_css_class,
                                          menu=menu,
                                          default_if=default_if,
                                          value_type=value_type,
                                          row_style=row_style,
                                          **kwargs)
        elif isinstance(value, datetime.date):
            return self.add_date_entry(value=value,
                                       label=label,
                                       hidden=hidden,
                                       html_override=html_override,
                                       menu=menu,
                                       default_if=default_if,
                                       value_type=value_type,
                                       row_style=row_style,
                                       **kwargs)
        elif hasattr(value, 'through'):
            # ``placeholder`` reaches the row the badges are drawn into, so an empty relation's
            # ``default`` is drawn muted as an empty scalar's is. Left in this method's own
            # arguments, it never got there, and the fallback looked like a value.
            return self._add_many_to_many_field(label=label,
                                                query=value,
                                                default=default,
                                                placeholder=placeholder,
                                                html_override=html_override,
                                                entry_css_class=entry_css_class,
                                                css_class=entry_css_class,
                                                menu=menu,
                                                default_if=default_if,
                                                value_type=value_type,
                                                row_style=row_style,
                                                **kwargs)
        else:
            if value is None or value == '' or default_if:
                value = default
                is_default = True
            else:
                is_default = False

            if is_default and placeholder:
                if isinstance(placeholder, str):
                    value = placeholder
                entry_css_class = ((entry_css_class or '') + ' text-muted font-italic fst-italic').strip()

            if boolean_icon and not is_default and isinstance(value, bool):
                if value:
                    icon = 'fas fa-check text-success'
                else:
                    icon = 'fas fa-times text-danger'
                value = ''

            if number_format is not None and not is_default and isinstance(value, (int, float)):
                if isinstance(number_format, int) and not isinstance(number_format, bool):
                    value = f"{float(value):,.{number_format}f}"
                else:
                    value = f"{value:,}"

            if sparkline and isinstance(value, (list, tuple)) and len(value) > 1:
                nums = [float(v) for v in value if isinstance(v, (int, float))]
                if len(nums) > 1:
                    min_v, max_v = min(nums), max(nums)
                    rng = max_v - min_v or 1
                    w, h = 80, 20
                    if sparkline == 'bar':
                        bar_w = w / len(nums)
                        bars = ''.join(
                            f'<rect x="{i * bar_w}" y="{h - (v - min_v) / rng * h}" '
                            f'width="{bar_w * 0.8}" height="{(v - min_v) / rng * h}" fill="currentColor"/>'
                            for i, v in enumerate(nums)
                        )
                        value = mark_safe(f'<svg width="{w}" height="{h}" style="vertical-align:middle">{bars}</svg>')
                    else:
                        points = ' '.join(
                            f'{i * w / (len(nums) - 1)},{h - (v - min_v) / rng * h}'
                            for i, v in enumerate(nums)
                        )
                        value = mark_safe(
                            f'<svg width="{w}" height="{h}" style="vertical-align:middle">'
                            f'<polyline points="{points}" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>')

            multiple_parts = isinstance(value, (list, tuple))

            if value_method is not None:
                if multiple_parts:
                    value = [value_method(v) for v in value]
                else:
                    value = value_method(value)
            if value_type is not None or field_type is not None:
                if multiple_parts:
                    if isinstance(field_type, (list, tuple)):
                        value = [self.get_value_from_type(v, value_type, ft, is_default, **kwargs)
                                 for v, ft in zip(value, field_type)]
                    else:
                        value = [self.get_value_from_type(v, value_type, field_type,
                                                          is_default, **kwargs) for v in value]
                else:
                    value = self.get_value_from_type(value, value_type, field_type, is_default, **kwargs)
            # html_override and merge_string are the caller's markup, and the value put into
            # them is escaped unless it is marked safe -- the result is markup either way.
            if html_override is not None:
                if multiple_parts:
                    value = [mark_safe(html_override.replace('%1%', escape_value(v))) for v in value]
                else:
                    value = mark_safe(html_override.replace('%1%', escape_value(value)))

            if multiple_parts and kwargs.get('merge', False):
                merge_string = kwargs.get('merge_string', ' ')
                multiple_parts = False
                value = mark_safe(merge_string.join(['' if x is None else escape_value(x) for x in value]))

            if menu is not None and isinstance(menu, (list, tuple)):
                menu = HtmlMenu(self.request, self.button_menu_type).add_items(*menu)
            row_style_html = None
            if (row_style is not None and row_style in self._row_styles) or self._default_row_styles is not None:

                if row_style is not None:
                    html_row_style = self._row_styles[row_style]
                else:
                    html_row_style = self._row_styles[self._default_row_styles]

                value_dict = {'value': value,
                              'label': label,
                              'link': link,
                              **kwargs}
                if menu is not None:
                    value_dict['menu'] = menu.render()
                # The style is the caller's markup; what fills it is escaped unless it is
                # marked safe, as {{ }} would print it. See _RowStyleFormatter.
                row_style_html = mark_safe(_row_style_formatter.vformat(html_row_style, (), value_dict))

            if css_class_method is not None:
                css_class = css_class_method(value)

            if timestamp and isinstance(value, (datetime.datetime, datetime.date)):
                if not tooltip:
                    fmt = '%Y-%m-%d %H:%M:%S' if isinstance(value, datetime.datetime) else '%Y-%m-%d'
                    tooltip = value.strftime(fmt)
                value = timesince(value) + ' ago'

            if truncate is not None and not auto_link and isinstance(value, str) and len(value) > truncate:
                if not tooltip:
                    tooltip = value
                value = value[:truncate] + '\u2026'

            if auto_link and isinstance(value, str):
                # Escaped first, so that the only markup in the result is the links.
                value = escape_value(value)
                value = re.sub(r'(https?://\S+)', r'<a href="\1" target="_blank">\1</a>', value)
                value = re.sub(r'(?<!["\'/=])(\b[\w.+-]+@[\w-]+\.[\w.-]+\b)', r'<a href="mailto:\1">\1</a>', value)
                value = mark_safe(value)

            if badge is True:
                # The colour half of `class="badge ..."`, which the pack spells its own way:
                # Bootstrap 5's text-bg- picks a contrasting foreground where 4's badge-
                # carried one of its own.
                badge = pack_class('entry_badge', self.request)

            if progress_bar is True:
                progress_bar = 'bg-primary'
            if progress_bar and not _is_percentage(value):
                # The value is written into `style="width:...%"` as well as shown, and escaping
                # leaves a semicolon alone there -- so a value that is not a number draws no bar,
                # only the value. A progress bar is a number or nothing.
                progress_bar = None

            if image is True:
                image = '40px'

            if popover is not None:
                if isinstance(popover, str):
                    popover = {'content': popover, 'title': ''}

            rating_range = None
            if rating is not None:
                if rating is True:
                    rating = 5
                rating_range = list(range(rating))

            if old_value is not None:
                if number_format is not None and isinstance(old_value, (int, float)):
                    if isinstance(number_format, int) and not isinstance(number_format, bool):
                        old_value = f"{float(old_value):,.{number_format}f}"
                    else:
                        old_value = f"{old_value:,}"
                else:
                    old_value = str(old_value)

            entry = {'label': label,
                     'html': value,
                     'entry_css_class': entry_css_class,
                     'css_class': css_class or '',
                     'row_css_class': row_css_class or '',
                     'multiple_lines': multiple_parts,
                     'link': link,
                     'tooltip': tooltip,
                     'value_link': value_link,
                     'badge': badge,
                     'icon': icon,
                     'copy_to_clipboard': copy_to_clipboard,
                     'menu': menu,
                     'row_style_html': row_style_html,
                     'prefix': prefix,
                     'suffix': suffix,
                     # Written into a style attribute by the row templates: checked, not escaped.
                     'status_dot': css_colour(status_dot),
                     'progress_bar': progress_bar,
                     'image': image,
                     'help_text': help_text,
                     'popover': popover,
                     'separator': separator,
                     'rating': rating,
                     'rating_range': rating_range,
                     'old_value': old_value,
                     **kwargs}
            return entry

    def get_value_from_type(self, value, value_type, field_type, is_default, **kwargs):
        """
        Hook method for transforming a value based on its type before rendering.

        This method can be overridden in subclasses to apply formatting or conversions
        for specific `value_type`s or Django `field_type`s.

        Args:
            value (any): The raw value to transform.
            value_type (str): An explicit type hint (e.g., 'currency', 'percent', etc.).
            field_type (Field): The Django model field instance, if available.
            is_default (bool): Whether the value is a default fallback rather than real data.
            **kwargs: Additional context passed from the entry logic.

        Returns:
            any: The transformed value, or the original value by default.

        Example:
            def get_value_from_type(self, value, value_type, field_type, is_default, **kwargs):
                if value_type == 'currency':
                    return f"£{value:,.2f}"
                return super().get_value_from_type(value, value_type, field_type, is_default, **kwargs)
        """
        return value

    def process_data(self):
        """
        Internal method that populates card content depending on its group type.

        For datatable-type cards, this initializes the datatable (if not already set), attaches it
        to `self.extra_card_info`, and calls the appropriate `setup_table_*` method on the view.

        For standard cards with `call_details_data=True`, it attempts to call a view method to load
        additional content (e.g., `get_<code>_data()` or `get_details_data()`).

        Behavior:
            - CARD_TYPE_DATATABLE / CARD_TYPE_ORDERED_DATATABLE:
                - Initializes the table using `add_table()` or `add_ordered_table()`.
                - Attaches it to `self.extra_card_info['datatable']`.
                - Looks up a table setup method on the view:
                    * `setup_table_<custom>` (if `setup_table` key is set)
                    * `setup_table_<code>` (fallback if available)
                    * `setup_table` (default)
                - Adds the table to `view.tables[code]` if that dict exists.

            - CARD_TYPE_STANDARD:
                - If `call_details_data` is True:
                    * Tries to call `get_<code>_data(card, details_object)` if defined on the view.
                    * Otherwise falls back to `get_details_data(card, details_object)`.

        Side Effects:
            - Mutates `self.extra_card_info` and potentially `self.view.tables`.

        Notes:
            - This method is called internally, usually during rendering or card setup.
            - Assumes `self.view` has the required setup/data methods.
        """
        if (self.group_type in (CARD_TYPE_DATATABLE, CARD_TYPE_ORDERED_DATATABLE) and
                self.extra_card_info['datatable'] is None):

            datatable_model = self.extra_card_info['datatable_model']
            table_id = self.extra_card_info['datatable_id']
            if self.extra_card_info['datatable'] is None:
                if self.group_type == CARD_TYPE_ORDERED_DATATABLE:
                    table = self.add_ordered_table(table_id=table_id,
                                                   model=datatable_model,
                                                   order_field=self.extra_card_info['order_field'])
                else:
                    table = self.add_table(table_id=table_id, model=datatable_model)
                self.extra_card_info['datatable'] = table
            else:
                table = self.extra_card_info['datatable']
            setup_table_field = 'setup_table'
            if self.extra_card_info['setup_table'] is not None:
                field_setup_table_field = f'setup_table_{self.extra_card_info["setup_table"]}'
                if hasattr(self.view, field_setup_table_field):
                    setup_table_field = field_setup_table_field
            elif self.code is not None:
                field_setup_table_field = f'setup_table_{self.code}'
                if hasattr(self.view, field_setup_table_field):
                    setup_table_field = field_setup_table_field

            getattr(self.view, setup_table_field)(details_object=self.details_object, table=table)
            if hasattr(self.view, 'tables'):
                self.view.tables[self.code] = table
        elif self.group_type == CARD_TYPE_LINKED_DATATABLES:
            self._process_linked_datatables()
        elif self.group_type == CARD_TYPE_ACCORDION:
            self._process_accordion()
        elif self.group_type == CARD_TYPE_RAIL:
            self._process_rail()
        elif self.group_type == CARD_TYPE_STANDARD and self.call_details_data:
            if self.code is not None and hasattr(self.view, f'get_{self.code}_data'):
                getattr(self.view, f'get_{self.code}_data')(card=self, details_object=self.details_object)
            elif hasattr(self.view, 'get_details_data'):
                getattr(self.view, 'get_details_data')(card=self, details_object=self.details_object)

    def _process_linked_datatables(self):
        """Initialize all datatables for a linked datatables card."""
        datatables_config = self.extra_card_info.get('datatables', [])
        initialized_tables = []
        total = len(datatables_config)

        for i, dt_config in enumerate(datatables_config):
            table_id = dt_config['id']
            model = dt_config['model']
            title = dt_config.get('title', table_id.replace('_', ' ').title())
            linked_field = dt_config.get('linked_field')
            css_class = dt_config.get('css_class', '')

            table = DatatableTable(table_id=table_id, model=model, view=self.view)

            setup_table_field = f'setup_table_{table_id}'
            if hasattr(self.view, setup_table_field):
                getattr(self.view, setup_table_field)(details_object=self.details_object, table=table)

            # Add arrow column to tables that link to the next table or to a page
            row_link = dt_config.get('row_link')
            if i < total - 1 or row_link:
                arrow_col = ColumnBase(column_name='_arrow', field=None, table=table, model=model)
                arrow_col.title = ''
                arrow_col.options['calculated'] = True
                arrow_col.column_defs['orderable'] = False
                arrow_col.column_defs['className'] = 'linked-dt-arrow'
                arrow_col.column_defs['width'] = '30px'
                arrow_col.row_result = lambda data_dict, page_results: '\u25B6'
                table.columns.append(arrow_col)

            # First table loads data normally; subsequent linked tables start empty
            if i > 0 and linked_field:
                table.ajax_data = False
                table.table_data = []

            if hasattr(self.view, 'tables'):
                self.view.tables[table_id] = table

            if row_link:
                from django_datatables.helpers import get_url, DUMMY_ID
                row_link_url = get_url(row_link)
            else:
                row_link_url = None

            menu = dt_config.get('menu')
            if menu and not isinstance(menu, HtmlMenu):
                html_menu = HtmlMenu(self.request, 'button_group')
                html_menu.add_items(*menu)
                menu = html_menu

            initialized_tables.append({
                'table': table,
                'id': table_id,
                'title': title,
                'linked_field': linked_field,
                'css_class': css_class,
                'index': i,
                'row_link': row_link_url,
                'menu': menu,
            })

        self.extra_card_info['initialized_tables'] = initialized_tables

    def _process_accordion(self):
        """Initialize accordion panels. Each panel contains a card rendered as its body content."""
        panels_config = self.extra_card_info.get('panels', [])
        initialized_panels = []

        for i, panel in enumerate(panels_config):
            panel_id = panel.get('id', f'{self.code}_panel_{i}')
            title = panel.get('title', f'Panel {i + 1}')
            expanded = panel.get('expanded', i == 0)
            icon = panel.get('icon')
            header_css_class = panel.get('header_css_class', '')
            ajax_load = panel.get('ajax_load', False)
            card = panel.get('card')
            refuse_if_stacked(self.view, card, 'an accordion panel')

            initialized_panels.append({
                'id': panel_id,
                'title': title,
                'expanded': expanded,
                'icon': icon,
                'header_css_class': header_css_class,
                'ajax_load': ajax_load,
                'card': card,
                'index': i,
            })

        self.extra_card_info['initialized_panels'] = initialized_panels

    def _process_rail(self):
        """Lay a rail card's panels out as icon columns and panes (``add_rail_card``).

        Every column, nested ones included, becomes one entry of ``rail_columns`` and every panel
        with no ``panels`` of its own one entry of ``rail_panes``, listed flat in depth-first order:
        a column comes before the columns nested in it, so the ones on show read left to right.
        Each column has one active button -- the panel marked ``expanded``, or its first -- and the
        columns and pane on show are those the active buttons lead to from the first column. A
        column off that path keeps its own active button, which is where it opens next time.

        Ids are built from each panel's position under the card's code, so two branches holding
        panels of the same name cannot write the same id twice.
        """
        columns = []
        panes = []
        drawn = set()

        def walk(panels, column_id, parent_id, on_path):
            if not isinstance(panels, (list, tuple)):
                raise ValueError(f'A rail\'s panels are a list of dicts; got {panels!r}')
            loose = next((panel for panel in panels if not isinstance(panel, dict)), None)
            if loose is not None:
                raise ValueError(f'A rail\'s panels are a list of dicts; got {loose!r} in it')
            buttons = []
            columns.append({'id': column_id, 'parent': parent_id, 'visible': on_path, 'buttons': buttons})
            active = next((i for i, panel in enumerate(panels) if panel.get('expanded')), 0)
            for i, panel in enumerate(panels):
                node_id = f'{column_id}_{i}'
                title = panel.get('title')
                if title is None:
                    title = f'Panel {i + 1}'
                button = {
                    'id': node_id,
                    'title': title,
                    # The tooltip and accessible name are text: a title marked safe gives its words,
                    # its entities read once, and is escaped as text when written.
                    'label': unescape(strip_tags(title)) if isinstance(title, SafeData) else str(title),
                    'icon': panel.get('icon'),
                    'active': i == active,
                }
                buttons.append(button)
                children = panel.get('panels')
                if children is not None and not children:
                    raise ValueError(f'Rail panel {title!r} has an empty column of panels; leave the panel '
                                     f'out, or give it a card')
                if children:
                    if panel.get('card') is not None:
                        raise ValueError(f'Rail panel {button["title"]!r} holds both panels and a card; '
                                         f'a panel opens a column or a pane, not both')
                    button['column'] = f'{node_id}_col'
                    walk(children, button['column'], node_id, on_path and i == active)
                else:
                    card = panel.get('card')
                    refuse_if_stacked(self.view, card, 'a rail panel')
                    if card is not None:
                        if id(card) in drawn:
                            raise ValueError(f'Card {card.code!r} is in two panes of rail {self.code!r}; it '
                                             f'would be drawn twice, with its DOM ids there twice')
                        drawn.add(id(card))
                    button['pane'] = f'{node_id}_pane'
                    panes.append({'id': button['pane'], 'button': node_id, 'title': button['title'],
                                  'icon': button['icon'], 'card': card, 'visible': on_path and i == active})

        panels = self.extra_card_info.get('panels') or []
        if panels:
            walk(panels, f'{self.code}_rail', '', True)
        self.extra_card_info['rail_columns'] = columns
        self.extra_card_info['rail_panes'] = panes

    def add_table(self, model, table_id=None):
        """
        Internal helper to create and attach a standard (non-orderable) datatable to the card.

        Args:
            model (Model): The Django model backing the table.
            table_id (str, optional): Optional identifier for the datatable instance.

        Returns:
            DatatableTable: The constructed datatable instance (with `ajax_data` set to False).

        Side Effects:
            - Sets `self.extra_card_info['datatable']` to the new table.
        """
        _refuse_if_stack(self)
        table = DatatableTable(table_id=table_id, model=model, view=self.view)
        self.extra_card_info['datatable'] = table
        table.ajax_data = False
        return table

    def add_ordered_table(self, model, order_field, table_id=None):
        """
        Internal helper to create and attach an ordered datatable with drag-and-drop support.

        Args:
            model (Model): The Django model to be rendered in the table.
            order_field (str): The field used to determine row ordering (e.g., 'order').
            table_id (str, optional): Optional identifier for the table.

        Returns:
            OrderedDatatable: The constructed ordered datatable with reorder plugin enabled.

        Side Effects:
            - Adds the `Reorder` plugin to the table.
            - Sets `self.extra_card_info['datatable']` to the new table.
            - Disables `ajax_data`.
        """
        _refuse_if_stack(self)
        table = OrderedDatatable(table_id=table_id,
                                 model=model,
                                 view=self.view,
                                 order_field=order_field)
        table.add_plugin(Reorder)
        table.ajax_data = False
        self.extra_card_info['datatable'] = table
        return table

    def get_created_modified_dates(self, details_object):
        """
        Returns the created and modified timestamps from the given object, if available and enabled.

        This method checks whether `show_created_modified_dates` is enabled and whether the
        `details_object` has `created` and `modified` attributes. If so, it returns them as a tuple.

        Args:
            details_object (object): The object from which to retrieve the `created` and `modified` timestamps.

        Returns:
            tuple[datetime, datetime] or None:
                A tuple containing (created, modified) if available; otherwise, None.
        """
        if (self.show_created_modified_dates and details_object and
                hasattr(details_object, 'created') and hasattr(details_object, 'modified')):
            return details_object.created, details_object.modified
        return None

    def datatable_sort(self, **kwargs):
        """
        Updates the order of rows in an ordered datatable based on a new sort sequence.

        This method is typically called after a "Move Up" / "Move Down" action in the UI,
        where the frontend sends a list of new positions for items in the table.

        Args:
            **kwargs:
                sort (list of tuples): A list of (new_order, object_id) pairs representing the updated order.

        Example:
            kwargs['sort'] = [
                (1, 42),  # Object with ID 42 should now be first
                (2, 37),  # Object with ID 37 should now be second
                ...
            ]

        Behavior:
            - Keeps the pairs to rows the card's table shows (``table_rows``): the ids come from the
              page, so a row the table's filters or the view's query hook leave out is not written.
            - Saves, through django-advanced-datatables' ``reorder``, each row whose order changed
              (in one transaction from its 1.0.15 release). A payload whose positions or ids cannot be
              read writes nothing (``sort_data_within``).

        Notes:
            - Requires `self.extra_card_info['order_field']` to be set (e.g. 'order').
            - `self.extra_card_info['datatable_model']` must be the model class for the table.
            - Minimizes writes by only updating rows where the order actually differs.
        """
        model = self.extra_card_info['datatable_model']
        reorder(model, self.extra_card_info['order_field'],
                sort_data_within(model, kwargs.get('sort'), self.table_rows()))

    def table_rows(self):
        """The rows of the card's table the page shows: a queryset of its model where the rows are an unsliced
        queryset, otherwise ``{'pk': ...}`` for each row, for ``sort_data_within`` to search.

        Read as a row edit reads them: the view's ``page_table_query`` (its ``get_<code>_query`` hook) where it has
        one, otherwise the table's own query, with ``max_records`` off. A card with no table shows no rows.
        """
        model = self.extra_card_info['datatable_model']
        table = self.extra_card_info.get('datatable')
        if table is None:
            return model.objects.none()
        max_records, table.max_records = table.max_records, None
        try:
            page_table_query = getattr(self.view, 'page_table_query', None)
            query = page_table_query(self.code, table) if page_table_query else table.get_query()
        finally:
            table.max_records = max_records
        if isinstance(query, QuerySet) and not query.query.is_sliced and not query.query.combinator:
            return model.objects.filter(pk__in=query.values('pk'))
        id_column = table.setup_column_id()
        key = id_column.field if id_column is not None else 'pk'
        # Searched by sort_data_within, not sent back to the database: one statement naming every row's key runs past
        # the database's limit on parameters for a long list.
        return [{'pk': row[key]} for row in query if isinstance(row, dict) and row.get(key) is not None]

    @staticmethod
    def label_from_field(field, field_type):
        """
        Generates a human-readable label from a field name or type.

        This utility is typically used to auto-generate labels for fields when one is not explicitly provided.

        Args:
            field (str or any): The field name, usually a string. Can include slashes or double underscores.
            field_type (Field, optional): A Django model field or similar object. If it has a `verbose_name`,
                                          that is used as the label (capitalized).

        Returns:
            str: A human-readable label derived from the field name or verbose name.

        Examples:
            label_from_field("user__email", None)       # → "Email"
            label_from_field("created_at", None)        # → "Created At"
            label_from_field("camelCaseField", None)    # → "Camel Case Field"
        """
        if field_type is not None and hasattr(field_type, 'verbose_name') and field_type.verbose_name is not None:
            return field_type.verbose_name.capitalize()
        elif type(field) == str and len(field) > 0:
            field_no_path = field.split('/')[-1].split('__')[-1]
            if field_no_path.find('_') > 0:
                return field_no_path.replace('_', ' ').title()
            else:
                title = field_no_path[0].upper()
                for letter in field_no_path[1:]:
                    if letter.isupper():
                        title += ' '
                    title += letter
                return title

    def add_rows(self, *args, default='N/A', hidden=False, extra_row_kwargs=None):
        """
        Adds multiple rows to the card in a flexible, declarative format.

        Each argument can be:
          - A string: treated as a field name (used to fetch from `details_object`).
          - A dict: passed as keyword arguments to `add_entry()`, with support for per-entry overrides.
          - A list or tuple: passed directly to `add_row()` for manual row construction.

        Common options like `default` and `hidden` are applied to all entries unless overridden.

        Args:
            *args: Variable-length list of fields, dicts, or (args) for `add_row()`.
            default (str, optional): Default value to display if no value is found. Defaults to 'N/A'.
            hidden (bool, optional): Whether to hide the entry/row if not overridden per-entry.
            extra_row_kwargs (dict, optional): Additional kwargs applied to each entry (unless overridden).

        Example:
            card.add_rows(
                'name',
                {'field': 'email', 'label': 'Email Address'},
                ('first_name', 'last_name'),  # calls add_row with multiple fields
                default='Not available',
                extra_row_kwargs={'entry_css_class': 'text-muted'}
            )
        """
        if extra_row_kwargs is None:
            extra_row_kwargs = {}
        for arg in args:
            if isinstance(arg, str):
                self.add_entry(field=arg, default=default, hidden=hidden, **extra_row_kwargs)
            elif isinstance(arg, dict):
                if 'default' not in arg:
                    arg['default'] = default
                if 'hidden' not in arg:
                    arg['hidden'] = hidden
                self.add_entry(**arg, **extra_row_kwargs)
            elif isinstance(arg, (list, tuple)):
                self.add_row(*arg)

    def add_tiles(self, tiles, empty_message=None, width=None):
        """Render the card's body as a grid of small tiles, one per object.

        The tile equivalent of add_entry/add_rows: where those draw label/value rows, this
        draws a wrapping row of small bordered cards, each with a heading, an optional
        subheading, a few meta lines, an optional image, an optional badge and an edit
        pencil. It is the shape `add_link_gallery_card` renders for links, for any object::

            card = self.add_card('colours', title='Colours & Finishes')
            card.add_tiles(
                [Tile(key=f'colour_finish_{cf.pk}',
                      heading=cf.colour.name,
                      subheading=cf.finish.name,
                      meta=[cf.price_display,
                            ('none in stock', 'text-danger') if not cf.stock else f'{cf.stock} in stock'],
                      edit_url=cf.modal_url,
                      badge='Default' if cf.is_default else None)
                 for cf in colour_finishes],
                empty_message='No colours or finishes yet. Use Add above to add one.',
                width='150px',
            )

        Everything a tile shows is escaped except `Tile.heading_html` -- see :class:`Tile`.

        The card renders through the `tiles` template, which this sets: a template_name given
        to add_card() is replaced, because the tiles are body content that only this template
        draws. Called more than once, it adds to the grid rather than replacing it.

        Args:
            tiles (list): :class:`Tile` objects, or dicts of the same fields.
            empty_message (str, optional): Shown in place of the grid when there are no tiles.
                Nothing is drawn without one.
            width (str, optional): The width of one tile, as a CSS length. Defaults to the
                stylesheet's 150px. Worth setting for a tile holding something that must not
                wrap -- a two-part measurement, say.

        Returns:
            CardBase: The card, so the call can be chained onto add_card().
        """
        _refuse_if_stack(self)
        self.extra_card_info.setdefault('tiles', []).extend(Tile.build(tile) for tile in tiles)
        if empty_message is not None:
            self.extra_card_info['tiles_empty_message'] = empty_message
        if width is not None:
            self.extra_card_info['tiles_width'] = width
        self.template_name = 'tiles'
        self.requires_card_css = True
        return self

    def add_banner_tiles(self, tiles, empty_message=None, width=None, slider=None, filters=None,
                         filter_style=None, filter_all_label=None, filter_selected=None, subtitle=None):
        """Render the card's body as a grid of :class:`BannerTile` cards.

        The card it is called on is the master card -- its header, menu and footer stay as
        they are -- and each tile is a card of its own inside it::

            card = self.add_card('training', title='Your training')
            card.add_banner_tiles(
                [BannerTile(key=f'course_{c.pk}', title=c.name, description=c.summary,
                            banner_label=c.category.name, banner_icon=c.category.icon,
                            step=f'Step {n} of {len(courses)}',
                            stats=[('fas fa-play-circle', f'{c.lessons} lessons')],
                            progress=c.progress_for(user), status=c.status_for(user),
                            action_label='Start', action_url=c.get_absolute_url())
                 for n, c in enumerate(courses, 1)],
                empty_message='No courses assigned yet.',
            )

        ``slider=True`` puts the tiles in one horizontal, swipeable row instead of a grid,
        with prev/next arrows and a dot per tile -- the shape for ``layout='feature'``
        promotions, though any layout can be a slide.

        A learning path at the head of the grid is a ``BannerTile(layout='highlight')`` first
        in the list. A single course on its own is the same call with one tile; pass ``border='none'`` to
        add_card() as well to drop the master card's box around it.

        Like add_tiles, this sets the card's template (replacing any template_name given to
        add_card()), and called more than once it adds to the grid.

        Args:
            tiles (list): :class:`BannerTile` objects, or dicts of the same fields.
            empty_message (str, optional): Shown in place of the grid when there are no tiles.
            width (str, optional): The width of one tile, as a CSS length. Defaults to the
                stylesheet's 260px. A feature tile's width is set by the stylesheet instead.
                It is written into a ``style`` attribute, so it must come from code.
            slider (bool, optional): True lays the tiles out as a slider, False as a grid.
                Left as None, it keeps what an earlier call set (a grid if none did).
            filters (list, optional): Buttons over the tiles that show only some of them: each
                a key, or a ``(key, label)`` pair. A tile shows under a button when the key is
                in its ``filter_keys``. Pressing one is done in the browser, with no request.
            filter_style (str, optional): ``'pills'`` (the default), round buttons, or
                ``'tabs'``, a row of tabs.
            filter_all_label (str, optional): The first button's text, which shows every tile.
                Defaults to ``'All'``; ``''`` draws no such button.
            filter_selected (str, optional): The key pressed when the page opens -- read by the
                view, from the query string, say, so a link can open on one. The tiles it hides
                are hidden as the page is drawn, not by script after it.
            subtitle (str, optional): A line of text over the tiles (and their filters).
                Escaped.

        Returns:
            CardBase: The card, so the call can be chained onto add_card().
        """
        _refuse_if_stack(self)
        # Build them all before changing anything, so one bad tile leaves the card as it was.
        tiles = [BannerTile.build(tile) for tile in tiles]
        if slider is not None:
            self.extra_card_info['banner_tiles_slider'] = bool(slider)
        self.extra_card_info.setdefault('banner_tiles', []).extend(tiles)
        # What the template draws, worked out once: a slider only when there is something to
        # slide, so an empty one is just the empty message.
        self.extra_card_info['banner_tiles_is_slider'] = bool(
            self.extra_card_info.get('banner_tiles_slider') and self.extra_card_info['banner_tiles'])
        if empty_message is not None:
            self.extra_card_info['banner_tiles_empty_message'] = empty_message
        if width is not None:
            self.extra_card_info['banner_tiles_width'] = width
        if subtitle is not None:
            self.extra_card_info['banner_tiles_subtitle'] = subtitle
        if filter_style is not None:
            if filter_style not in ('pills', 'tabs'):
                raise ValueError(f"filter_style is 'pills' or 'tabs'; got {filter_style!r}")
            self.extra_card_info['banner_tiles_filter_style'] = filter_style
        if filters is not None:
            self.extra_card_info['banner_tiles_filters'] = _banner_filters(filters)
        if filter_all_label is not None:
            self.extra_card_info['banner_tiles_filter_all'] = filter_all_label
        if filter_selected is not None:
            self.extra_card_info['banner_tiles_filter_selected'] = str(filter_selected)
        self._banner_filter_state()
        self.template_name = 'banner_tiles'
        self.requires_card_css = True
        return self

    def _banner_filter_state(self):
        """What the template needs to draw the filters, worked out once: the buttons, which is
        pressed, and the tiles that pressing it hides. A selection that is not one of the filters
        is forgotten, so a stale or hand-typed one shows every tile rather than none."""
        info = self.extra_card_info
        filters = info.get('banner_tiles_filters') or []
        selected = info.get('banner_tiles_filter_selected')
        if selected not in {key for key, _ in filters}:
            selected = None
        info['banner_tiles_filter_active'] = selected or ''
        info['banner_tiles_hidden'] = {
            tile.key for tile in info.get('banner_tiles', ()) if selected and selected not in tile.filter_keys}

    def add_sections(self, cards):
        """Make this card's body a stack of folding sections, one per card in ``cards``.

        For a record's sidebar -- contact, site, tags, priority -- where each part is a card of its
        own but a page of full cards is too much: each becomes a header the reader can fold, its
        title and menu taken from the card, its body the card's without its header::

            card = self.add_card('customer', title='Customer')
            card.add_sections([contact_card, site_card, tags_card])

        A card added empty (``add_card(is_empty=True)``) starts folded. ``None`` entries are
        skipped, and a dict of :class:`CardSection` fields (``{'card': c, 'folded': True}``) sets a
        section's title, menu or folding by hand. Each card is drawn in its section, for the build
        that made it, and nowhere else on the page -- so the cards are made in ``setup_cards()``
        each build, as cards are, and stacked once.

        Raises ``TypeError`` for an entry that is not a card, a dict or a section, and ``ValueError``,
        before anything is changed, for a dict without its card or with a key it does not take, a card
        already in a stack on the view, one built ``collapsed=`` (the section is its fold), a stack
        that would hold itself, section ids another card or table on the view has, or a card that
        already has a body of its own (empty, rows, a datatable, tiles, a ``template_name``). A
        section with no title raises when it is drawn. Rows or tiles added after it raise too.

        The stack is drawn by the pack's html card template, so this sets the card's template, and
        called more than once it adds to the stack. Opening a section re-measures its own
        datatables and fires a bubbling ``django-cards:section-toggle`` event; a fold the reader
        makes is remembered for the page, so an ajax redraw puts it back. Chrome is in
        ``cards/css/cards.css`` (``.django-card__section*``).

        Returns:
            CardBase: The card, so the call can be chained onto add_card().
        """
        if 'html' not in self.templates:
            raise ValueError(f'{type(self).__name__}.templates has no \'html\' entry, which draws a section '
                             f'stack: add one (cards/standard/html.html), as add_html_card needs too')
        if 'sections' not in self.extra_card_info:
            # What the card already is would be dropped for the stack without a word: an empty
            # card's message, a datatable registered on the view but never drawn, its own rows,
            # or a body another method set its template for (tiles, banner tiles, a template_name).
            if has_own_body(self) or self.template_name:
                raise ValueError(f'add_sections() makes a card\'s body its stack, and card {self.code!r} '
                                 f'already has one (empty, rows, or not a standard card)')
        # Built and checked before anything is changed, so a bad entry or a clash changes nothing.
        sections = build_sections(cards, register=False)
        _validate_sections(sections, stack=self)
        stack = self.extra_card_info.setdefault('sections', [])
        stack.extend(sections)
        _register_stack(self.view, stack)
        # Read (and called) by the html card template, so the sections' cards are drawn when
        # this card is, after cards_ready(), and once; it reads the sections when it does, so one
        # serves every add_sections() call. The html template, rather than one of its own, as
        # every card class has it: a subclass's own `templates` need not list a stack.
        if not callable(self.extra_card_info.get('html')):
            self.extra_card_info['html'] = _SectionsHtml(self).render
        self.template_name = 'html'
        # The sections run edge to edge; a body class the caller chose is kept.
        self.extra_card_context = {'card_body_css_class': 'card-body p-0', **(self.extra_card_context or {})}
        self.requires_card_css = True
        return self

    def get_export_data(self):
        data = []
        for row in self.rows:
            if row.get('type') in ('html', 'heading'):
                continue
            if row.get('type') == 'feed':  # a row each: the line, labelled with its when
                data += [{'label': _feed_text(item.when or ''), 'value': _feed_text(item.text)} for item in row['items']]
                continue
            if row.get('type') == 'facts':
                entries = [entry for column in row['columns'] for entry in column['entries']]
                # A column's note and ring are facts too, under its title.
                for column in row['columns']:
                    label = _feed_text(column.get('title') or '')
                    if column.get('note'):
                        data.append({'label': label, 'value': _feed_text(column['note'])})
                    if column.get('ring') is not None:
                        data.append({'label': label, 'value': f"{column['ring']}%"})
            else:
                entries = row.get('entries', [])
            for entry in entries:
                label = entry.get('label', '')
                value = entry.get('html', '')
                if isinstance(value, str):
                    value = re.sub(r'<[^>]+>', '', value)
                elif isinstance(value, (list, tuple)):
                    value = ', '.join(re.sub(r'<[^>]+>', '', str(v)) for v in value)
                else:
                    value = str(value)
                data.append({'label': label or '', 'value': value})
        return data

    #: The card templates whose body is one ``.card-body`` that can be made to scroll: alone in a
    #: ``scroll_cards`` region, a card drawn by one of these fills the region and scrolls its body.
    #: Named rather than excluded, as every other template sizes itself or lays its body out its own
    #: way -- a treegrid's own scrolling grid, an accordion, an iframe, a panel layout, a list
    #: selection's fixed-height body, a card layout's rows -- and would spill or scroll twice.
    REGION_FILLING_TEMPLATES = frozenset({'default', 'table', 'html', 'message', 'rail'})

    @property
    def fills_region(self):
        """Whether, alone in a panel region or tab under ``scroll_cards``, the card fills it and
        scrolls its own body: drawn by the template file of one of `REGION_FILLING_TEMPLATES` --
        by key or by path, and not a subclass's entry pointing that key at a template of its own --
        and not collapsible (it would fill the region folded)."""
        if self.group_type == CARD_TYPE_RAIL and self.extra_card_info.get('height', '100%') != '100%':
            # A rail given a height of its own keeps it; filling the region would override it.
            return False
        if self.enable_collapse or self.group_type == CARD_TYPE_PANEL_LAYOUT:
            # A nested panel layout is drawn by html.html too, but sizes itself.
            return False
        return self.template_path in {CardBase.templates[key]['name'] for key in self.REGION_FILLING_TEMPLATES}

    @property
    def template_path(self):
        """The template file this card renders with: its ``template_name`` (or its type's default)
        through its own ``templates``, or the name itself where that is a path."""
        # As _render_template resolves it: the type's default only where no template_name is set.
        name = self.template_name
        if name is None:
            name = self.template_defaults.get(self.group_type)
        entry = self.templates.get(name)
        return entry['name'] if entry is not None else name

    def as_menu(self, menu, menu_type=None):
        """``menu`` as the card holds one: a list of items made an HtmlMenu of ``menu_type`` (the
        card's button group unless given), anything else (an HtmlMenu, None) as it is."""
        if isinstance(menu, (list, tuple)):
            return HtmlMenu(self.request, menu_type or self.button_menu_type).add_items(*menu)
        return menu

    def _render_template(self, override_card_context=None):
        extra_card_context = self.extra_card_context
        context = {'card': self,
                   'request': self.request,
                   'card_types': {'standard': CARD_TYPE_STANDARD,
                                  'datatable': CARD_TYPE_DATATABLE,
                                  'ordered_datatable': CARD_TYPE_ORDERED_DATATABLE,
                                  'html': CARD_TYPE_HTML},
                   'show_header': self.show_header,
                   }

        if self.exportable:
            context['export_data'] = json.dumps(self.get_export_data())

        if extra_card_context is not None:
            context = {**context, **extra_card_context}
        if override_card_context is not None:
            context = {**context, **override_card_context}

        template_name = self.template_name
        if template_name is None:
            template_name = self.template_defaults.get(self.group_type)

        if template_name in self.templates:
            template = self.templates[template_name]['name']
            if 'context' in self.templates[template_name]:
                context = {**self.templates[template_name]['context'], **context}
        else:
            template = template_name

        if self.border:
            border_class = CARD_BORDER_CSS_CLASSES[self.border]
            context['card_css_class'] = f"{context.get('card_css_class', '')} {border_class}".strip()

        # Straight to the pack's copy where the flat name is cards' own forwarder; see
        # cards.packs.resolve_template.
        html = render_to_string(resolve_template(template, self.request), context)
        # A pivot filter left to the default classes is capped by cards.css (.django-card__pivot-filter).
        pivot_filter_default = context.get('show_pivot_table') and not context.get('pivot_filter_class')
        if self.border or self.requires_card_css or pivot_filter_default:
            html = card_css_once(self.request) + html
        return mark_safe(html)

    def render(self, override_card_context=None):
        """
        Renders the card as an HTML string using the appropriate template and context.

        When ajax_reload is enabled, wraps the output in a container div that serves
        as the stable target for AJAX content replacement.
        """
        html = self._render_template(override_card_context)
        if self.ajax_reload:
            return mark_safe(f'<div id="{self.code}_ajax" class="django-card__ajax">{html}</div>')
        return html

    def add_child_card_group(self, *args, div_css_class='', div_inner_css_class='',
                             div_inner_css='', override_card_context=None):
        """
        Adds a group of child cards to a layout- or group-style card.

        This method is only valid for cards with `group_type` set to `CARD_TYPE_CARD_GROUP` or `CARD_TYPE_CARD_LAYOUT`.
        It defines a logical grouping of cards for rendering within a layout card, with optional CSS classes
        and per-card context overrides.

        Args:
            *args: One or more card instances to include in the child group.
            div_css_class (str, optional): CSS class applied to the outer wrapper div of the group.
            div_inner_css_class (str, optional): CSS class applied to the inner wrapper div around the cards.
            div_inner_css (str, optional): Inline CSS styles for the inner wrapper div.
            override_card_context (dict, optional): Optional context overrides for each child card.

        Raises:
            Exception: If the card is not a layout- or group-type card.

        Side Effects:
            - Appends a dictionary to `self.child_card_groups` representing the child group configuration.

        Example:
            layout_card = self.add_layout_card()

            layout_card.add_child_card_group(
                child_1_card,
                div_css_class='col-6 float-left',
                div_inner_css='border-style: solid; border-color: red',
                override_card_context={'item_css': 'color: blue'}
            )

            layout_card.add_child_card_group(
                child_2_card,
                div_css_class='col-6 float-left'
            )
        """
        if self.group_type not in [CARD_TYPE_CARD_GROUP, CARD_TYPE_CARD_LAYOUT]:
            raise Exception('This will only work for card group')
        for card in args:
            refuse_if_stacked(self.view, card, 'a card group')
        self.child_card_groups.append({'div_css_class': div_css_class,
                                       'div_inner_css_class': div_inner_css_class,
                                       'div_inner_css': div_inner_css,
                                       'cards': args,
                                       'override_card_context': override_card_context})
