// Flat-team (Molter) manual pairing: click an entry (player or empty table)
// to select it as White (button turns primary); click again to deselect;
// click a second entry to create the pairing. No transient bye board.
let _flatPairSelection = null;
let _flatPairSelectionButton = null;
function flatPairToggle(button) {
    const entity = button.dataset.pairEntity;
    const row = button.closest('tr');
    if (_flatPairSelection === entity) {
        // Click the same entry again to deselect.
        if (row) row.classList.remove('flat-pair-selected');
        _flatPairSelection = null;
        _flatPairSelectionButton = null;
        return;
    }
    if (_flatPairSelection === null) {
        // First pick: highlight its row (it becomes White).
        if (row) row.classList.add('flat-pair-selected');
        _flatPairSelection = entity;
        _flatPairSelectionButton = button;
        return;
    }
    const container = button.closest('[data-flat-pair-url]');
    if (!container) {
        return;
    }
    const url = container.dataset.flatPairUrl
        .replace('__FIRST__', _flatPairSelection)
        .replace('__SECOND__', entity);
    if (_flatPairSelectionButton) {
        const firstRow = _flatPairSelectionButton.closest('tr');
        if (firstRow) firstRow.classList.remove('flat-pair-selected');
    }
    _flatPairSelection = null;
    _flatPairSelectionButton = null;
    htmx.ajax('PATCH', url, {target: 'body'});
}

function setSize() {
    //  We store the size of the viewport, without the scrollbars, in CSS variables #}
    //  This is necessary since dvh/dwh is broken on Chrome
    let vw = document.documentElement.clientWidth;
    let vh = document.documentElement.clientHeight;
    document.documentElement.style.setProperty('--vw', `${vw}px`);
    document.documentElement.style.setProperty('--vh', `${vh}px`);

    // We store the (dynamic) header height, useful for sticking things under it.
    // Measured to the fraction: rounded, it leaves a sliver between the header
    // and what sticks under it, through which the rows scrolling by show.
    let headerHeight = document.getElementById('top-nav-wrapper')?.getBoundingClientRect().height ?? 0;
    document.documentElement.style.setProperty('--header-height', `${headerHeight}px`);

    // A status bar pinned along the top of a table pushes the table's own
    // pinned header down by its height
    const statusBar = document.querySelector('.table-status-bar-wrapper');
    const statusBarHeight = statusBar && getComputedStyle(statusBar).top !== 'auto'
        ? statusBar.getBoundingClientRect().height : 0;
    document.documentElement.style.setProperty('--table-status-bar-height', `${statusBarHeight}px`);
}

setSize();

// The browser tab names the page and its event, so that several open tabs can
// be told apart. htmx swaps the body without the head, so the title is set
// here after each swap.
function setPageTitle() {
    // Tab panes that are not shown carry titles of their own.
    const page = [...document.querySelectorAll('[data-page-title]')]
        .find(element => element.checkVisibility())?.dataset.pageTitle
        || document.querySelector('[data-default-page-title]')?.dataset.defaultPageTitle;
    const context = document.querySelector('[data-page-context]')?.dataset.pageContext;
    const parts = [page, context, 'Sharly Chess'].map(part => part?.trim()).filter(Boolean);
    document.title = parts.filter((part, index) => parts.indexOf(part) === index).join(' · ');
}

window.addEventListener('DOMContentLoaded', setPageTitle);
window.addEventListener('htmx:historyRestore', setPageTitle);

window.addEventListener('resize', setSize);
window.addEventListener('htmx:afterSettle', function (event) { setSize(); closeTooltipsAfterRequest(event); setPageTitle(); });

const collectionInteractiveSelector = [
    'a',
    'button',
    'input',
    'select',
    'textarea',
    'label',
    '[role="button"]',
    '[contenteditable="true"]',
    '[hx-get]',
    '[hx-post]',
    '[hx-put]',
    '[hx-patch]',
    '[hx-delete]',
    '[data-bs-toggle]',
    '.handle',
].join(',');

window.addEventListener('click', function (event) {
    const item = event.target.closest(
        '[data-collection-row-href], [data-collection-card-href]'
    );
    if (
        !item
        || event.target.closest(collectionInteractiveSelector)
        || !window.getSelection()?.isCollapsed
    ) {
        return;
    }
    window.location.assign(
        item.dataset.collectionRowHref || item.dataset.collectionCardHref
    );
});

window.addEventListener('keydown', function (event) {
    const item = event.target.closest(
        '[data-collection-row-href], [data-collection-card-href]'
    );
    if (
        !item
        || event.target !== item
        || !['Enter', ' '].includes(event.key)
    ) {
        return;
    }
    event.preventDefault();
    window.location.assign(
        item.dataset.collectionRowHref || item.dataset.collectionCardHref
    );
});

// Dispatches a websocket event as a `ws:<event>` custom event on the body.
// Returns false for a message that is not an event.
function dispatchWsMessage(message) {
    let msg;
    try {
        msg = JSON.parse(message);
    } catch (e) {
        return false;
    }
    if (!msg.event) {
        return false;
    }
    document.body.dispatchEvent(new CustomEvent("ws:" + msg.event,  msg.data || {}));
    return true;
}

window.addEventListener("htmx:wsBeforeMessage", function(evt) {
    if (dispatchWsMessage(evt.detail.message)) {
        evt.preventDefault();
    }
});

// The events sent while a socket was down are lost: once it is open again,
// ws:reconnected lets the page catch up.
const openedWsElements = new WeakSet();
window.addEventListener('htmx:wsOpen', function(evt) {
    if (openedWsElements.has(evt.target)) {
        document.body.dispatchEvent(new CustomEvent('ws:reconnected'));
    }
    openedWsElements.add(evt.target);
});

window.addEventListener('htmx:beforeRequest', function (evt) {
    const path = evt.detail.requestConfig?.path || '';
    if (path.includes('/pairing/set-result/')) {
        ignoreNextRefreshMessage();
    }
});

const tooltipSelector = '[data-bs-toggle="tooltip"]';

const TOOLTIP_ICONS = {
    info: 'bi-info-circle-fill',
    warning: 'bi-exclamation-triangle',
    error: 'bi-exclamation-triangle-fill',
};

// The tooltips written by the tooltip_attributes() template function name
// their kind in data-sc-tooltip, from which their style and icon are drawn.
function getOrCreateTooltip(element) {
    const kind = element.dataset.scTooltip;
    if (kind === undefined) {
        return bootstrap.Tooltip.getOrCreateInstance(element);
    }
    return bootstrap.Tooltip.getOrCreateInstance(element, {
        html: true,
        customClass: `sharly-chess-tooltip-${kind === 'warning' || kind === 'error' ? kind : 'info'}`,
        title: () => {
            const text = element.getAttribute('data-bs-title') || '';
            const icon = TOOLTIP_ICONS[kind];
            return icon ? `<i class='${icon}'></i> ${text}` : text;
        },
    });
}

// The frames of a tooltip run apart from the application, whatever the text of
// the tooltip holds.
function showTooltipFrames() {
    document.querySelectorAll('.tooltip iframe[data-srcdoc]').forEach((frame) => {
        frame.setAttribute('sandbox', 'allow-scripts');
        frame.srcdoc = frame.dataset.srcdoc;
        frame.removeAttribute('data-srcdoc');
    });
}

document.addEventListener('inserted.bs.tooltip', showTooltipFrames);

// A tooltip goes as soon as the page or any part of it scrolls, rather than
// staying behind or drifting with what it points at. None shows again until
// the pointer moves: the browser hovers whatever scrolls under a still
// pointer, sending moves that leave the pointer where it was.
let tooltipsHeldByScroll = false;
let pointerPosition = null;
let pointerPositionAtScroll = null;

window.addEventListener('mousemove', (event) => {
    pointerPosition = {x: event.clientX, y: event.clientY};
    if (
        tooltipsHeldByScroll
        && (pointerPositionAtScroll === null
            || pointerPosition.x !== pointerPositionAtScroll.x
            || pointerPosition.y !== pointerPositionAtScroll.y)
    ) {
        tooltipsHeldByScroll = false;
    }
}, {capture: true, passive: true});

window.addEventListener('scroll', () => {
    tooltipsHeldByScroll = true;
    pointerPositionAtScroll = pointerPosition;
    if (!document.querySelector('.tooltip') || typeof bootstrap === 'undefined') {
        return;
    }
    document.querySelectorAll('[aria-describedby^="tooltip"]').forEach((element) => {
        bootstrap.Tooltip.getInstance(element)?.hide();
    });
    $('body .tooltip').remove();
}, {capture: true, passive: true});

// A request the user sends from under a tooltip takes the open tooltips away
// before the content they point at is swapped.
document.addEventListener('htmx:beforeSend', (event) => {
    if (
        event.detail?.requestConfig?.triggeringEvent?.isTrusted
        && event.target instanceof Element
        && event.target.closest(tooltipSelector)
    ) {
        $('body .tooltip').remove();
    }
});

function closeTooltips () {
    if (typeof bootstrap !== 'undefined' && bootstrap.Tooltip) {
        document.querySelectorAll(tooltipSelector).forEach((element) => {
            bootstrap.Tooltip.getInstance(element)?.hide();
        });
    }
    // Remove tooltip elements orphaned by HTMX swaps.
    $('body .tooltip').remove();
}

// Leaving the window, as when a link opens in another browser tab, takes the
// open tooltips away. Coming back gives the focus back to the element that
// had it, which shows its tooltip again with the pointer elsewhere: a button
// or a link with a tooltip gives up the focus, which a field being filled in
// keeps.
window.addEventListener('blur', () => {
    closeTooltips();
    const focused = document.activeElement;
    if (
        focused instanceof HTMLElement
        && focused.closest(tooltipSelector)
        && !focused.matches('input, select, textarea, [contenteditable="true"]')
    ) {
        focused.blur();
    }
});

function removeOrphanedTooltips () {
    document.querySelectorAll('body .tooltip').forEach((tip) => {
        if (!tip.id || !document.querySelector(`[aria-describedby~="${tip.id}"]`)) {
            tip.remove();
        }
    });
}

// A request the user did not start (a websocket notification, a load, a
// poll) can come in at any time, such as several times a second while a
// database downloads: it must not close the tooltip being read.
function closeTooltipsAfterRequest (event) {
    const triggeringEvent = event.detail?.requestConfig?.triggeringEvent;
    if (triggeringEvent?.isTrusted) {
        closeTooltips();
    } else {
        removeOrphanedTooltips();
    }
}

window.addEventListener('click', function(event) {
    const trigger = event.target instanceof Element
        ? event.target.closest(tooltipSelector)
        : null;
    const tooltip = trigger
        && typeof bootstrap !== 'undefined'
        && bootstrap.Tooltip
        ? bootstrap.Tooltip.getInstance(trigger)
        : null;
    tooltip?.dispose();
    closeTooltips();
    if (trigger && tooltip) {
        const reactivateTooltip = () => {
            if (trigger.isConnected) {
                getOrCreateTooltip(trigger);
            }
        };
        trigger.addEventListener('mouseleave', reactivateTooltip, { once: true });
        trigger.addEventListener('focusout', reactivateTooltip, { once: true });
    }
}, true);

// The copy buttons (copy_button() of the admin components) put the text of
// their data-sc-copy in the clipboard, then show for a while whether it went.
// The clipboard API only exists on a secure page (https or localhost): from
// another device of the network, the text is copied from a hidden field. The
// field goes next to the button, where an open modal lets it take the focus.
const COPY_FEEDBACK_DELAY = 2000;

async function copyToClipboard(text, near) {
    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch {
            // falls back on the hidden field
        }
    }
    const field = document.createElement('textarea');
    field.value = text;
    field.setAttribute('readonly', '');
    field.style.position = 'fixed';
    field.style.top = '0';
    field.style.left = '0';
    field.style.opacity = '0';
    (near?.parentElement || document.body).appendChild(field);
    field.select();
    let copied = false;
    try {
        copied = document.execCommand('copy');
    } catch {
        copied = false;
    }
    field.remove();
    near?.focus({ preventScroll: true });
    return copied;
}

window.addEventListener('click', async function (event) {
    const button = event.target instanceof Element
        ? event.target.closest('[data-sc-copy]')
        : null;
    if (!button) return;
    event.preventDefault();
    const copied = await copyToClipboard(button.dataset.scCopy, button);
    const icon = button.querySelector('i');
    if (!icon) return;
    if (button.dataset.scCopyIcon === undefined) {
        button.dataset.scCopyIcon = icon.className;
        button.dataset.scCopyLabel = button.getAttribute('aria-label') || '';
    }
    clearTimeout(button.scCopyTimeout);
    icon.className = copied
        ? 'bi-clipboard-check text-success'
        : 'bi-exclamation-triangle-fill text-danger';
    icon.setAttribute('aria-hidden', 'true');
    button.setAttribute(
        'aria-label',
        copied ? button.dataset.scCopied : button.dataset.scCopyFailed
    );
    button.scCopyTimeout = setTimeout(() => {
        icon.className = button.dataset.scCopyIcon;
        button.setAttribute('aria-label', button.dataset.scCopyLabel);
    }, COPY_FEEDBACK_DELAY);
});

// Close the player search results dropdown when clicking outside of it.
window.addEventListener('click', function (event) {
    const results = document.getElementById('search-results');
    if (!results || !results.classList.contains('dropdown-menu') || !$(results).is(':visible')) return;
    const target = event.target instanceof Element ? event.target : null;
    if (target && target.closest('#player-search-widget')) return;
    $(results).hide();
});

function closeAirPickers () {
    if (!datePickers) return;
    Object.values(datePickers).forEach((picker) => {
        try {
            if (picker && !picker.isDestroyed) picker.hide();
        } catch (e) {
            // ignore
        }
    });
}

// Enable Bootstrap tooltips cf https://getbootstrap.com/docs/5.3/components/tooltips/
function activateTooltips (root = document) {
    if (typeof bootstrap === 'undefined' || !bootstrap.Tooltip) return;

    const tooltipTriggers = [];
    if (root instanceof Element && root.matches(tooltipSelector)) {
        tooltipTriggers.push(root);
    }
    if (root.querySelectorAll) {
        tooltipTriggers.push(...root.querySelectorAll(tooltipSelector));
    }
    tooltipTriggers.forEach(getOrCreateTooltip);
}

function clearFieldError(field) {
    field.classList.remove('is-invalid');
    if (field.id) {
        document.getElementById(field.id + '-error')?.remove();
    }
}

function clearFormErrors(form) {
    form.querySelectorAll('.is-invalid').forEach(clearFieldError);
    form.querySelectorAll('.invalid-feedback').forEach(el => el.remove());
}

function clearFieldErrorsOnChange(form) {
    $(form).on('change', '.is-invalid', function() {
        clearFieldError(this);
    });
}

function scrollToFirstError() {
    var errorElements = document.querySelectorAll('#modal-wrapper .is-invalid');
    if (errorElements.length > 0) {
        const element = errorElements[0];
        element.scrollIntoView({
            behavior: "smooth",
            block: "start",
        });
        element.select();
        return true;
    }
    return false;
}

window.addEventListener("do_print", function(event) {
    const form = document.createElement('form');
    form.method = 'get';
    form.action = window.location.origin +
        '/document-view/' +
        event.detail.event_uniq_id + '/' +
        event.detail.document;
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'options';
    input.value = Object.keys(event.detail.options).map(k => k + '=' + event.detail.options[k]).join('|');
    form.appendChild(input);
    form.target = '_blank';
    document.body.appendChild(form);
    form.submit();
    document.body.removeChild(form);
})

window.addEventListener("do_print_championship", function(event) {
    const form = document.createElement('form');
    form.method = 'get';
    form.action = window.location.origin +
        '/championship-document-view/' +
        event.detail.championship_uniq_id + '/' +
        event.detail.document;
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'options';
    input.value = Object.keys(event.detail.options).map(k => k + '=' + event.detail.options[k]).join('|');
    form.appendChild(input);
    form.target = '_blank';
    document.body.appendChild(form);
    form.submit();
    document.body.removeChild(form);
})

// The settings of the pairing settings form are printed without being
// saved, so they are posted to the new tab.
window.addEventListener("do_print_pairing_settings", function(event) {
    const form = document.createElement('form');
    form.method = 'post';
    form.action = event.detail.url;
    form.target = '_blank';
    for (const [name, value] of new FormData(document.getElementById('modal-form'))) {
        const input = document.createElement('input');
        input.type = 'hidden';
        input.name = name;
        input.value = value;
        form.appendChild(input);
    }
    document.body.appendChild(form);
    form.submit();
    document.body.removeChild(form);
})

window.addEventListener("download_ready", function () {
    // Workaround for htmx not automatically doing this when redirecting
    // https://github.com/bigskysoftware/htmx/issues/3189
    document.getElementById("please-wait").classList.remove("htmx-request");
});

function renumberPlayerTableRows() {
    var cells = document.querySelectorAll("#players-table .index");
    cells.forEach((cell, i) => {
        cell.textContent = '' + (i + 1);
    });
}

window.addEventListener("renumber_players_and_close_modal", function(event) {
    renumberPlayerTableRows();
    closeModal();
});

window.addEventListener("renumber_players", function(event) {
    renumberPlayerTableRows();
});

window.addEventListener("show.bs.tooltip", function(event) {
    if (tooltipsHeldByScroll) {
        event.preventDefault();
        return;
    }
    if ($(event.target).hasClass('sidebar-tooltip') && !$('body').hasClass('compact-sidebar')) {
        event.preventDefault();
    }
    // A trigger that wraps a dropdown is still being hovered once the menu is
    // open, so the tooltip would come back over the items the pointer moves to.
    if (event.target.querySelector?.('.dropdown-menu.show')) {
        event.preventDefault();
    }
});

window.addEventListener("show.bs.dropdown", function(event) {
    // Close tooltip when a dropdown is opened
    closeTooltips();
    // Limit a scrolling menu to the larger of the spaces above and below its
    // button, the side Popper then opens it on.
    const menu = event.target.parentElement?.querySelector(':scope > .dropdown-menu-scroll');
    if (menu) {
        const button = event.target.getBoundingClientRect();
        const room = Math.max(button.top, document.documentElement.clientHeight - button.bottom);
        menu.style.maxHeight = `${Math.max(room - 2 * DROPDOWN_MARGIN, 100)}px`;
    }
});

// The space left between a menu and the edges of the window.
const DROPDOWN_MARGIN = 8;

// Open a hover-opened dropdown submenu on the side its parent submenu opened
// on (the right for a first-level one), or on the other side when it does not
// fit there; when it fits on neither, on the side with more room. It is level
// with its item, or higher up when it would run off the bottom of the window,
// and scrolls when it is taller than the window.
function positionDropdownSubmenu(submenu) {
    const menu = submenu.querySelector(':scope > .dropdown-menu');
    if (!menu) return;
    Object.assign(menu.style, {left: '0px', top: '0px'});
    const origin = menu.getBoundingClientRect();
    const item = submenu.getBoundingClientRect();
    const width = menu.offsetWidth;
    const viewportWidth = document.documentElement.clientWidth;
    const maxHeight = document.documentElement.clientHeight - 2 * DROPDOWN_MARGIN;
    const fullHeight = menu.scrollHeight + menu.offsetHeight - menu.clientHeight;
    const height = Math.min(fullHeight, maxHeight);
    const fitsRight = item.right + width <= viewportWidth;
    const fitsLeft = item.left - width >= 0;
    const prefersLeft = submenu.parentElement.closest('.dropdown-submenu-flip-left') !== null;
    let left;
    if (fitsLeft && fitsRight) {
        left = prefersLeft;
    } else if (fitsLeft || fitsRight) {
        left = fitsLeft;
    } else {
        left = item.left > viewportWidth - item.right;
    }
    submenu.classList.toggle('dropdown-submenu-flip-left', left);
    menu.classList.toggle('dropdown-menu-scroll', fullHeight > maxHeight);
    const x = left ? item.left - width + 1 : item.right - 1;
    const y = Math.max(DROPDOWN_MARGIN, Math.min(item.top, maxHeight + DROPDOWN_MARGIN - height));
    Object.assign(menu.style, {
        maxHeight: `${maxHeight}px`,
        left: `${x - origin.left}px`,
        top: `${y - origin.top}px`,
    });
}
document.addEventListener('mouseover', function(event) {
    const submenu = event.target.closest && event.target.closest('.dropdown-submenu');
    if (submenu) {
        requestAnimationFrame(() => positionDropdownSubmenu(submenu));
    }
});
document.addEventListener('scroll', function() {
    document.querySelectorAll('.dropdown-submenu:hover').forEach(positionDropdownSubmenu);
}, {capture: true, passive: true});

const saveState = (element, isOpen) => {
    if (!element.id || element.classList.contains('collapse-state-not-saved')) return;
    const states = JSON.parse(localStorage.getItem('collapseStates') || '{}');
    states[element.id] = isOpen;
    localStorage.setItem('collapseStates', JSON.stringify(states));
};

function clearCollectionCollapseStates(collectionKey) {
    const states = JSON.parse(localStorage.getItem('collapseStates') || '{}');
    const idPrefix = `collection-${collectionKey}-details-`;
    Object.keys(states).forEach(id => {
        if (id.startsWith(idPrefix)) {
            delete states[id];
        }
    });
    localStorage.setItem('collapseStates', JSON.stringify(states));
}

// Listen globally for Bootstrap collapse show/hide
window.addEventListener('show.bs.collapse', e => saveState(e.target, true));

window.addEventListener('hide.bs.collapse', e => saveState(e.target, false));

const restoreTriggersState = (id, isOpen) => {
    const selector = `[data-bs-toggle="collapse"][data-bs-target="#${id}"], [data-bs-toggle="collapse"][href="#${id}"]`;
    document.querySelectorAll(selector).forEach(trigger => {
        trigger.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
        trigger.classList.toggle('collapsed', !isOpen);
    });
};

const restoreState = () => {
  const states = JSON.parse(localStorage.getItem('collapseStates') || '{}');
  Object.entries(states).forEach(([id, isOpen]) => {
    const el = document.getElementById(id);
    if (!el || el.classList.contains('collapse-state-not-saved')) return;
    if (isOpen) {
        // Immediately show, bypassing Bootstrap animation
        el.classList.add('show');
        el.style.height = 'auto';
        el.setAttribute('aria-expanded', 'true');
    } else {
        el.classList.remove('show');
        el.style.height = '';
        el.setAttribute('aria-expanded', 'false');
    }
    restoreTriggersState(id, isOpen);
  });
};

$(document).ready(restoreState);

window.addEventListener('htmx:beforeCleanupElement', function(event) {
    // Dispose Bootstrap state before HTMX removes a tooltip trigger.
    const element = event.target;
    if (
        typeof bootstrap !== 'undefined'
        && bootstrap.Tooltip
        && element instanceof Element
        && element.matches(tooltipSelector)
    ) {
        bootstrap.Tooltip.getInstance(element)?.dispose();
    }
});

window.addEventListener('htmx:afterRequest', function(event) {
    // Refresh once after all out-of-band swaps.
    activateTooltips();
    renderHumanizedTimeControls();
    closeTooltipsAfterRequest(event);
    closeAirPickers();
});

window.addEventListener('htmx:afterSettle', function(event) {
    restoreState();
    // The content that has just been swapped in needs its tooltips: it is not
    // in the page yet when htmx:afterRequest activates them.
    activateTooltips(event.target);
});


function reloadWithMessagesPreserved() {
    sessionStorage.setItem("preserve_scroll_y", window.scrollY.toString());
    const msgDiv = document.getElementById('messages');
    if (msgDiv) {
        sessionStorage.setItem('preserve_messages_html', msgDiv.innerHTML);
    }
    location.reload();
}

window.addEventListener('request_refresh', () => {
    reloadWithMessagesPreserved();
});

function maybeRemoveMe(elt) {
    var timing = elt.getAttribute('remove-me') || elt.getAttribute('data-remove-me')
    if (timing) {
        setTimeout(function() {
            elt.parentElement.removeChild(elt)
        }, htmx.parseInterval(timing))
    }
}

// After page load, restore
window.addEventListener('DOMContentLoaded', () => {
    const html = sessionStorage.getItem('preserve_messages_html');
    if (html !== null) {
        const msgDiv = document.getElementById('messages');
        if (msgDiv) {
            msgDiv.innerHTML = html;
            // The HTML remove me extension only runs after an HTMX swap. We need to remove the preserved elements
            // after a reload too.
            msgDiv.querySelectorAll('[remove-me],[data-remove-me]').forEach(maybeRemoveMe);
        }
        sessionStorage.removeItem('preserve_messages_html');
    }

    // Restore scroll
    const scrollY = sessionStorage.getItem("preserve_scroll_y");
    if (scrollY !== null) {
        setTimeout(() => {
            window.scrollTo({ top: parseInt(scrollY, 10), behavior: 'instant' });
        }, 0);
        sessionStorage.removeItem("preserve_scroll_y");
    }
});

function debounce(callback, delay){
    var timer;
    return function(){
        var args = arguments;
        var context = this;
        clearTimeout(timer);
        timer = setTimeout(function(){
            callback.apply(context, args);
        }, delay)
    }
}

function toggle_password(event, id) {
    event.preventDefault();
    hide = $(id).attr("type") == 'text'
    $(id).attr('type', hide ? 'password' : 'text');
    $(id + '-toggle-password').addClass(hide ? 'bi-eye-slash-fill' : 'bi-eye-fill');
    $(id + '-toggle-password').removeClass(hide ? 'bi-eye-fill' : 'bi-eye-slash-fill');
}

function toggle_sidebar(e) {
    e.preventDefault();
    const body = $("body");
    if (body.hasClass('compact-sidebar')) {
        body.removeClass('compact-sidebar');
        localStorage.setItem('sidebar-state', 'expanded');
    } else {
        body.addClass('compact-sidebar');
        localStorage.setItem('sidebar-state', 'compact');
    }
}

// Below the drawer breakpoint the sidebar slides over the content instead of
// taking a column of its own, so a phone keeps the full width for the page.
function toggle_sidebar_drawer(e) {
    e.preventDefault();
    $('body').toggleClass('sidebar-drawer-open');
}

function close_sidebar_drawer() {
    $('body').removeClass('sidebar-drawer-open');
}

$(document).on('click', '#sidebar-nav a, #sidebar-nav button', function () {
    // A submenu toggle stays in the drawer; only navigation closes it.
    const toggle = $(this).attr('data-bs-toggle');
    if (toggle === 'collapse' || toggle === 'dropdown') {
        return;
    }
    close_sidebar_drawer();
});

// On a narrow screen a toolbar's secondary controls are folded away behind a
// "more" button, leaving only the ones the tab marks as worth a permanent row.
function toggle_top_nav(e) {
    e.preventDefault();
    $('body').toggleClass('top-nav-expanded');
}

function errorBeep() {
    var snd = new Audio("/static/sounds/error-beep.wav");
    snd.play();
}

function normalizeText(str) {
    return str
        .toLowerCase()
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "");
}

function init_sidebar() {
    const body = $("body");
    if (body) {
        if (localStorage.getItem('sidebar-state') == 'compact') {
            body.addClass('compact-sidebar');
        } else {
            body.removeClass('compact-sidebar');
        }
    }
}

// Select2

var select2OpenCloseDisabled = false;

$(document).on('select2:opening', '.sharly-chess-select2', function (e) {
    if (select2OpenCloseDisabled) {
        e.preventDefault();
    };
});
$(document).on('select2:close', '.sharly-chess-select2', function (e) {
    if (select2OpenCloseDisabled) {
        e.preventDefault();
    } else {
        var evt = "scroll.select2";
        $(e.target).parents().off(evt);
        $(window).off(evt);
    }
});

// Prevent the dropdown from blinking when deselecting multiple options
$(document).on('select2:unselect', '.sharly-chess-select2', function (e) {
    select2OpenCloseDisabled = true;
    setTimeout(function(){
        select2OpenCloseDisabled = false;
    }, 100);
});

// Selects that sit in the page rather than in a form field, set up wherever
// they appear. A native list would open in the system's colours.
function initInlineSelect2(root) {
    $(root).find('select.inline-select2').addBack('select.inline-select2')
        .not('.select2-hidden-accessible')
        .each(function () {
            const select = $(this);
            const modal = select.closest('.modal');
            select.select2({
                theme: 'bootstrap-5',
                width: 'auto',
                minimumResultsForSearch: 10,
                dropdownParent: modal.length ? modal : $(document.body),
                language: {
                    noResults: () => window.SC_I18N.noResults,
                },
            });
            // select2 announces a pick with a jQuery event, which htmx and
            // native listeners never hear.
            select.on('select2:select', function () {
                this.dispatchEvent(new Event('change', { bubbles: true }));
            });
            if (select.is('[data-fit-widest-option]')) {
                document.fonts.ready.then(() => fitSelect2ToWidestOption(select));
            }
        });
}

// htmx keeps the page as markup to show it again on Back, and the scripts
// that set the selects up run again then: a select2 still drawn in that
// markup would stay beside the new one, lifeless.
document.addEventListener('htmx:beforeHistorySave', (event) => {
    $(event.detail.historyElt).find('select.select2-hidden-accessible').each(function () {
        try {
            $(this).select2('destroy');
        } catch (e) {
            console.warn('Could not remove a select2 before saving the page to history', e);
        }
    });
});

// Widens an inline select to its longest option, so that the buttons beside
// it stay in place whichever option is chosen. Only the text is measured: the
// page may not be laid out yet when the select is set up.
function fitSelect2ToWidestOption(select) {
    const rendered = select.next('.select2-container')
        .find('.select2-selection__rendered');
    if (!rendered.length) {
        return;
    }
    const style = getComputedStyle(rendered[0]);
    const probe = document.createElement('span');
    Object.assign(probe.style, {
        position: 'absolute',
        visibility: 'hidden',
        whiteSpace: 'nowrap',
        fontFamily: style.fontFamily,
        fontSize: style.fontSize,
        fontWeight: style.fontWeight,
        letterSpacing: style.letterSpacing,
    });
    document.body.appendChild(probe);
    const widest = Math.max(...select.find('option').map(function () {
        probe.textContent = $(this).text().trim();
        return probe.getBoundingClientRect().width;
    }).get());
    probe.remove();
    const padding = style.boxSizing === 'border-box'
        ? parseFloat(style.paddingLeft) + parseFloat(style.paddingRight)
        : 0;
    rendered.css('min-width', Math.ceil(widest + padding) + 'px');
}

htmx.onLoad(initInlineSelect2);
// htmx announces new content only once it has settled, after the browser may
// have painted it: set the selects up as soon as they are swapped in, so that
// the page is never drawn without them.
document.addEventListener('htmx:afterSwap', () => initInlineSelect2(document.body));

// Show an error among the messages of the page, as those of the server are.
function showErrorMessage(text) {
    const template = document.getElementById('error-message-template');
    const message = template.content.cloneNode(true);
    message.querySelector('.error-message-text').textContent = text;
    document.getElementById('messages').prepend(message);
}

async function downloadFile(el, formId) {
    const url = new URL(el.dataset.exportUrl, window.location.origin);

    if (formId) {
        const form = document.getElementById(formId);
        if (form) {
            const formData = new FormData(form);
            for (const [key, value] of formData.entries()) {
                url.searchParams.append(key, value.toString());
            }
        }
    }

    try {
        const response = await fetch(url, { headers: { 'HX-Request': 'true' } });
        const contentType = response.headers.get('content-type') || '';
        const disposition = response.headers.get('content-disposition');

        // If server returned a file
        if (contentType.startsWith('application/') || disposition) {
            // Turn it into a blob for download
            const blob = await response.blob();
            const a = document.createElement('a');
            const downloadUrl = URL.createObjectURL(blob);
            const filename = disposition
                ?.split('filename=')[1]
                ?.replaceAll('"', '') || 'download';
            a.href = downloadUrl;
            a.download = filename;
            document.body.appendChild(a);
            a.click();
            // Safari cancels the download if the anchor or the blob URL goes
            // away before it has taken the file over.
            setTimeout(() => {
                a.remove();
                URL.revokeObjectURL(downloadUrl);
            }, 30000);
            return;
        }

        // Allow errors to be displayed
        const html = await response.text();
        const target = response.headers.get('HX-Retarget') || 'body';
        const swapStyle = response.headers.get('HX-Reswap') || 'innerHTML';
        htmx.swap(target, html, { swapStyle });
    } catch (err) {
        console.error('Export failed', err);
        const { downloadError } = document.getElementById('error-message-template').dataset;
        showErrorMessage(`${downloadError} (${err.message})`);
    }
}

const datePickers = {};

function getAirDatePickerSelectedDates(
    value,
    inputType,
    rangeSeparator,
    valueToDate,
    dateRegex,
    datetimeRegex,
) {
    if (inputType === 'datetime') {
        if (datetimeRegex.test(value)) return [valueToDate(value)];
    } else if (inputType === 'date') {
        if (dateRegex.test(value)) return [valueToDate(value)];
    } else if (inputType === 'date-range') {
        if (dateRegex.test(value)) return [valueToDate(value)];
        if (value.includes(rangeSeparator)) {
            const [start, stop] = value.split(rangeSeparator);
            if (dateRegex.test(start) && dateRegex.test(stop)) {
                return [valueToDate(start), valueToDate(stop)];
            }
        }
    }
    return [];
}

function formatISODate(date) {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
}

function setPrintTournamentPlayerSelectOptions(
    playersPerTournamentId,
    optionId,
    documentIds=[],
    addEmptyOption=false,
) {

    const tournamentSelect = $('.modal #tournament');
    const playerSelect = $('.modal #' + optionId);
    function updatePlayers() {
        const tId = parseInt(tournamentSelect.val(), 10);
        const players = playersPerTournamentId[tId] || {};

        playerSelect.empty();
        if (addEmptyOption) {
            playerSelect.append(
                $('<option>', {
                    value: '',
                    text: '-- ' + window.SC_I18N.selectPlayer + ' --',
                })
            );
        }

        // Add players
        players.forEach(player => {
            playerSelect.append(
                $('<option>', {
                    value: player.id,
                    text: player.full_name,
                })
            );
            playerSelect.prop('disabled', false);
        });
        playerSelect.trigger('change');
        setTimeout(() => {
            // Waits for the call stack to be cleared (i.e. the end of the `change` event)
            $('.select2-search__field').css('width', '100%');
        }, 0);
    }
    tournamentSelect.on('change', updatePlayers);
    const documentSelect = $('.modal #document');
    if (documentIds.includes(documentSelect.val())){
        updatePlayers();
    } else {
        // wait for the option to be visible to load it
        documentSelect.on('change', function () {
            if (
                documentIds.includes($(this).val()) &&
                playerSelect.children().length === 0
            ) {
                updatePlayers();
            }
        });
    }
}

function setPrintTournamentTeamSelectOptions(
    teamsPerTournamentId,
    optionId,
    documentIds=[],
) {
    const tournamentSelect = $('.modal #tournament');
    const teamSelect = $('.modal #' + optionId);
    function updateTeams() {
        const tId = parseInt(tournamentSelect.val(), 10);
        const teams = teamsPerTournamentId[tId] || [];

        teamSelect.empty();
        teams.forEach(team => {
            teamSelect.append(
                $('<option>', {
                    value: team.id,
                    text: team.name,
                })
            );
            teamSelect.prop('disabled', false);
        });
        teamSelect.trigger('change');
        setTimeout(() => {
            $('.select2-search__field').css('width', '100%');
        }, 0);
    }
    tournamentSelect.on('change', updateTeams);
    const documentSelect = $('.modal #document');
    if (documentIds.includes(documentSelect.val())) {
        updateTeams();
    } else {
        documentSelect.on('change', function () {
            if (
                documentIds.includes($(this).val()) &&
                teamSelect.children().length === 0
            ) {
                updateTeams();
            }
        });
    }
}

var refreshMessagesIgnored = 0;

// A page that tells the arbiter about new results or check-ins, rather than
// putting them in place, leaves out the message their own action brings.
function ignoreNextRefreshMessage() {
    if (document.querySelector('[data-refresh-message-source]')) {
        refreshMessagesIgnored += 1;
    }
}
function getIsNextRefreshMessageIgnored() {
    if (refreshMessagesIgnored > 0) {
        refreshMessagesIgnored -= 1;
        return true;
    }
    return false;
}

// A screen whose requests are slow cannot say so to anyone on site: the
// browser times each of them, and those that took long are written to the
// server's log, phase by phase, so that the log tells whether the time went
// in the browser, on the network or in the server.
const SLOW_REQUEST_MS = 3000;

// The timing of a page's own load can be delivered more than once.
const reportedSlowRequests = new Set();

function reportSlowRequest(entry) {
    const url = new URL(entry.name, window.location.origin);
    if (url.origin !== window.location.origin || !url.pathname.startsWith('/view/')) {
        return;
    }
    const key = `${entry.entryType} ${entry.name} ${entry.startTime}`;
    if (reportedSlowRequests.has(key)) {
        return;
    }
    reportedSlowRequests.add(key);
    const requestStart = entry.requestStart || entry.fetchStart;
    const responseStart = entry.responseStart || requestStart;
    const phase = (end, start) => Math.max(0, end - start);
    fetch('/slow-request', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            url: url.pathname,
            kind: entry.initiatorType || entry.entryType,
            total: entry.duration,
            queued: phase(entry.fetchStart, entry.startTime),
            before_request: phase(requestStart, entry.fetchStart),
            lookup: phase(entry.domainLookupEnd, entry.domainLookupStart),
            connect: phase(entry.connectEnd, entry.connectStart),
            server: phase(responseStart, requestStart),
            download: phase(entry.responseEnd, responseStart),
            transfer_size: entry.transferSize || 0,
        }),
    }).catch(() => {});
}

// A screen says so while its refreshes are left unanswered, rather than pass for
// up to date. The browsers do not all time the requests that were given up, so
// the first refresh answered afterwards reports them.
let refreshesGivenUp = 0;
let refreshesGivenUpSince = 0;

function onRefreshGivenUp(event) {
    if (!event.detail.elt.classList?.contains('refresher')) {
        return;
    }
    if (refreshesGivenUp === 0) {
        refreshesGivenUpSince = performance.now();
    }
    refreshesGivenUp += 1;
    document.documentElement.classList.add('screen-late');
}

document.addEventListener('htmx:timeout', onRefreshGivenUp);
document.addEventListener('htmx:sendError', onRefreshGivenUp);
document.addEventListener('htmx:beforeOnLoad', (event) => {
    if (refreshesGivenUp === 0 || !event.detail.elt.classList?.contains('refresher')) {
        return;
    }
    document.documentElement.classList.remove('screen-late');
    fetch('/slow-request', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
            url: window.location.pathname,
            kind: 'refreshes-given-up',
            total: performance.now() - refreshesGivenUpSince,
            queued: 0,
            before_request: 0,
            connect: 0,
            server: 0,
            download: 0,
            transfer_size: 0,
            given_up: refreshesGivenUp,
        }),
    }).catch(() => {});
    refreshesGivenUp = 0;
});

if (window.PerformanceObserver && !window.slowRequestObserver) {
    const reportSlowEntries = (entries) => entries
        .filter((entry) => entry.duration >= SLOW_REQUEST_MS)
        .forEach(reportSlowRequest);
    window.slowRequestObserver = new PerformanceObserver((list) => {
        reportSlowEntries(list.getEntries());
    });
    try {
        window.slowRequestObserver.observe({type: 'resource', buffered: true});
        window.slowRequestObserver.observe({type: 'navigation', buffered: true});
    } catch (e) {
        window.slowRequestObserver.observe({entryTypes: ['resource', 'navigation']});
    }
    // Safari does not hand the timing of the page's own load to an observer
    // started while the page loads.
    window.addEventListener('load', () => setTimeout(() => {
        reportSlowEntries(performance.getEntriesByType('navigation'));
    }));
}

// The explainer of the display tabs: the choices on the left drive a preview
// of what the devices on the right would show.
function initDisplayExplainers() {
    document.querySelectorAll('.display-explainer:not([data-ready])').forEach((root) => {
        root.dataset.ready = '';
        startDisplayExplainer(root);
    });
}

function startDisplayExplainer(root) {
    const $ = (selector) => root.querySelector(selector);
    const $$ = (selector) => [...root.querySelectorAll(selector)];
    const t = JSON.parse($('.dx-strings').textContent);
    const escape = (text) => String(text).replace(/[&<>"]/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
    const fill = (template, values) => template.replace(/\{(\w+)\}/g, (_, key) => values[key]);

    const state = {
        layout: 'multi',
        open: 'screen',
        via: 'local',
        timer: false,
        sent: 'screen',
        page: 0, rotIndex: 0, menuIndex: 0, timerStart: Date.now(),
    };

    const names = ['ADAM', 'BERTRAND', 'CLAIRE', 'DUPONT', 'FAURE', 'GIRARD', 'HENRY', 'LAMBERT',
                   'MARTIN', 'NOËL', 'PETIT', 'ROUX', 'SIMON', 'THOMAS', 'VIDAL', 'ZOLA'];
    const results = ['1-0', '½-½', '0-1', '', ''];
    const pageLetters = [['A', 'F'], ['G', 'M'], ['N', 'Z']];

    const pairingRows = (offset, count) => '<table>' + Array.from({length: count}, (_, i) =>
        `<tr><td class="n">${i + 1 + offset}</td><td>${names[(offset + i * 2) % 16]}</td>`
        + `<td class="r">${results[(i + offset) % 5]}</td><td>${names[(offset + i * 2 + 7) % 16]}</td></tr>`
    ).join('') + '</table>';
    const alphabeticalRows = ([from, to]) => '<table>' + names
        .filter((name) => name[0] >= from && name[0] <= to).slice(0, 6)
        .map((name, i) => `<tr><td>${name}</td><td class="r"><i class="dx-colour ${['white', 'black'][i % 2]}"></i></td><td class="n">${i * 3 + 2}</td></tr>`)
        .join('') + '</table>';
    const title = (text, detail) => `<div class="set-title">${escape(text)}${detail ? ` <small>${escape(detail)}</small>` : ''}</div>`;

    const screens = {
        mine: () => state.layout === 'multi'
            ? {title: t.pairings, html: title('Open A', t.round) + pairingRows(0, 3) + title('Open B', t.round) + pairingRows(5, 2)}
            : {title: t.tournament_pairings, paged: true,
               html: title(`Open A · ${t.pages[state.page]}`, t.round) + alphabeticalRows(pageLetters[state.page])},
        ranking: () => ({title: t.ranking, html: title(t.tournament_ranking, t.after_round) + '<table>'
            + names.slice(0, 6).map((name, i) => `<tr><td class="n">${i + 1}</td><td>${name}</td><td class="r">${['2', '2', '1½', '1½', '1', '1'][i]}</td></tr>`).join('')
            + '</table>'}),
        results: () => ({title: t.results, html: title(t.results) + '<table>'
            + [0, 1, 2, 3, 4].map((i) => `<tr><td class="n">${i + 1}</td><td>${names[i * 3 % 16]}</td><td class="r">${results[i % 3]}</td><td>${names[(i * 3 + 5) % 16]}</td></tr>`).join('')
            + '</table>'}),
    };
    const group = ['mine', 'ranking', 'results'];

    function timerHtml(shown) {
        const left = Math.max(0, 300 - Math.floor((Date.now() - state.timerStart) / 1000) * 12);
        const share = left / 300;
        const color = share > .5 ? 'var(--dx-green)' : share > .15 ? 'var(--dx-orange)' : 'var(--dx-red)';
        const text = left > 0
            ? fill(t.timer_before, {round: 4, minutes: Math.floor(left / 60), seconds: String(left % 60).padStart(2, '0')})
            : fill(t.timer_after, {round: 4});
        return `<span class="dx-timer${shown ? ' on' : ''}" style="background:${color}"><i class="bi-stopwatch"></i> ${escape(text)}</span>`;
    }

    function content(what) {
        if (what === 'screen' || what === 'page') {
            const screen = screens.mine();
            const pager = screen.paged && what === 'screen'
                ? `<div class="dx-pager">${pageLetters.map((_, i) => `<i class="${i === state.page ? 'cur' : ''}"></i>`).join('')}</div>` : '';
            return {body: screen.html + pager, timer: state.timer};
        }
        if (what === 'rotator') {
            const key = group[state.rotIndex];
            const trail = group.map((k, i) => (i === state.rotIndex ? `<b>${escape(screens[k]().title)}</b>` : escape(screens[k]().title))).join(' → ') + ' <i class="bi-arrow-repeat"></i>';
            return {body: screens[key]().html + `<div class="dx-trail">${trail}</div>`,
                    timer: state.timer};
        }
        const key = group[state.menuIndex];
        const tabs = group.map((k, i) => {
            const screen = screens[k]();
            const drop = screen.paged
                ? `<span class="dx-drop">${t.pages.map((page, p) => `<i data-menu-page="${p}">${escape(page)}</i>`).join('')}</span>` : '';
            return `<span class="${i === state.menuIndex ? 'cur' : ''}" data-menu-tab="${i}">${escape(screen.title)}${screen.paged ? ' ▾' : ''}${drop}</span>`;
        }).join('');
        return {menu: tabs, body: screens[key]().html, timer: key === 'mine' && state.timer};
    }

    function screenHtml(what) {
        const c = content(what);
        return `<div class="dx-scr">${c.menu ? `<div class="dx-menu">${c.menu}</div>` : ''}`
            + `<div class="dx-scr-body">${timerHtml(c.timer)}${c.body}</div></div>`;
    }

    const shown = () => (state.open === 'channel' ? state.sent : state.open);

    function sendOptions() {
        const mine = screens.mine();
        const options = [['screen', mine.title]];
        if (state.layout === 'paged') {
            options.push(['page', fill(t.send_page, {screen: mine.title, page: t.pages[state.page]})]);
        }
        return options.concat([['rotator', t.rotator], ['menu', t.menu]]);
    }

    let lastKey = '';
    function render(force) {
        const pressed = (selector, value) => $$(selector).forEach((button) => button.setAttribute('aria-pressed', String(value(button))));
        pressed('[data-layout]', (b) => b.dataset.layout === state.layout);
        pressed('[data-open]', (b) => b.dataset.open === state.open);
        pressed('[data-via]', (b) => b.dataset.via === state.via);
        pressed('[data-timer-toggle]', () => state.timer);
        ['layout', 'open', 'via'].forEach((group) => {
            const chosen = $(`[data-${group}][aria-pressed="true"]`);
            $(`[data-hint="${group}"]`).textContent = chosen ? chosen.dataset.description : '';
        });
        const channel = state.open === 'channel';
        const local = state.via === 'local';
        if (state.sent === 'page' && state.layout !== 'paged') state.sent = 'screen';
        const what = shown();
        const key = [what, state.layout, state.rotIndex, state.menuIndex, state.page, state.via, channel,
                     state.timer].join('|');
        if (!force && key === lastKey) {
            const c = content(what);
            $$('[data-devices] .dx-timer').forEach((element) => { element.outerHTML = timerHtml(c.timer); });
            return;
        }
        lastKey = key;
        $('[data-caption]').textContent = channel ? t.caption_channel
            : fill(local ? t.caption_local : t.caption_link, {what: t['what_' + state.open]});
        $('[data-console]').classList.toggle('on', channel);
        if (channel) {
            $('[data-send]').innerHTML = sendOptions()
                .map(([k, label]) => `<button type="button" data-send-item="${k}" aria-pressed="${k === state.sent}">${escape(label)}</button>`)
                .join('');
        }
        const html = screenHtml(what);
        const devices = $('[data-devices]');
        const tablets = channel && !local;
        devices.classList.toggle('many', tablets);
        const projector = `<div class="dx-device"><div class="dx-frame">${html}</div><div class="dx-stand"></div>`
            + `<span>${escape(local ? t.local_device : channel ? t.projector : t.any_device)}</span></div>`;
        devices.innerHTML = projector + (tablets
            ? `<div class="dx-device"><div class="dx-tablets">${`<div class="dx-frame tablet">${html}</div>`.repeat(3)}</div><span>${escape(t.tablets)}</span></div>`
            : '');
    }

    root.addEventListener('click', (event) => {
        const target = event.target.closest('button, [data-menu-tab], [data-menu-page]');
        if (!target || !root.contains(target)) return;
        const data = target.dataset;
        if (data.layout) { state.layout = data.layout; state.page = 0; }
        if (data.open) {
            state.open = data.open;
            if (data.open !== 'channel') state.sent = data.open;
            state.rotIndex = 0; state.menuIndex = 0;
        }
        if (data.via) { state.via = data.via; }
        if (data.timerToggle !== undefined) { state.timer = !state.timer; state.timerStart = Date.now(); }
        if (data.sendItem) {
            state.sent = data.sendItem;
            state.rotIndex = 0; state.menuIndex = 0;
        }
        if (data.menuPage !== undefined) { state.menuIndex = 0; state.page = Number(data.menuPage); event.stopPropagation(); }
        else if (data.menuTab !== undefined) { state.menuIndex = Number(data.menuTab); }
        render(true);
    });

    let tick = 0;
    const interval = setInterval(() => {
        if (!document.contains(root)) { clearInterval(interval); return; }
        tick++;
        const what = shown();
        if (tick % 3 === 0) {
            if (what === 'rotator') {
                if (group[state.rotIndex] === 'mine' && state.layout === 'paged' && state.page < pageLetters.length - 1) state.page++;
                else { state.page = 0; state.rotIndex = (state.rotIndex + 1) % group.length; }
            } else if (state.layout === 'paged' && what === 'screen') {
                state.page = (state.page + 1) % pageLetters.length;
            }
        }
        render();
    }, 1000);

    render(true);
}
