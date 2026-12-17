let ignoreNextModalClose = false;
var modalForm;

function closeModal() {
    ignoreNextModalClose = false;
    var myModalEl = document.getElementById('modal-wrapper');
    var modal = bootstrap.Modal.getInstance(myModalEl);
    if (modal) {
        modal.hide();
    }
    closeTooltips();
    activateTooltips();
}

function isModalOpened() {
    return document.getElementById('modal-wrapper').classList.contains('show');
}

/* The element whose click opened the modal, while the content it requested is
   still on its way. */
var modalLoadingOpener = null;

window.addEventListener('show.bs.modal', function(event) {
    if (event.target.id === 'modal-wrapper') {
        modalLoadingOpener = event.relatedTarget || null;
    }
    var target = $(event.relatedTarget);
    if (!target) return;

    // After a modal closes, bootstrap refocuses the element causing the tooltip to reopen.
    // We disable the tooltip until the button loses focus.
    target.one("focus", function(event) {
        var parent = target.closest('*[data-bs-toggle="tooltip"]')
        if (parent) {
            parent.tooltip('disable');
            target.one('blur mouseover', function() {
                parent.tooltip('enable');
                target.blur();
                target.focus();
            })
        }

    })
});

function modalIsClosed() {
    return !document.getElementById('modal-wrapper').classList.contains('show');
}

var enterKeySubmitDisabled = false;

function handleModalOpened(static) {
    modalLoadingOpener = null;
    var modal = bootstrap.Modal.getOrCreateInstance('#modal-wrapper', {});

    // This is a hack to force the modal to be static
    // https://github.com/twbs/bootstrap/issues/35664
    // https://github.com/twbs/bootstrap/issues/35664#issuecomment-1028179994
    modal._config.backdrop = static ? 'static' : true;
    modal._config.keyboard = static ? false : true;

    if (modalIsClosed()) {
        // The modal is usually opened at this point, following a user action,
        // but this allows us to force open a modal from the server.
        modal.show();
    }

    modalForm = modal._element.querySelector("#modal-form");
    let eventListeners = $._data(modal._element, "events")
    if (!eventListeners || !eventListeners.keydown) { // avoid duplicate eventListeners
        $(modal._element).on("keydown", function(event) {
            if (event.key != "Enter") {
                return;
            }
            // Shift+Enter submits with the alternative of a split submit
            // button, from any field, the search field included.
            let submitter = event.shiftKey
                ? modal._element.querySelector("[data-sc-alternate-submit]")
                : null;
            if (!submitter && (!modalForm || event.target.getAttribute("type") === "search")) {
                return;
            }
            event.preventDefault();
            if (enterKeySubmitDisabled) {
                return;
            }
            enterKeySubmitDisabled = true;
            setTimeout(() => enterKeySubmitDisabled = false, 1000);
            if (submitter) {
                submitter.click();
            } else {
                modalForm.dispatchEvent(new CustomEvent("enterKeypressFromModal"));
            }
        })
    }

    closeTooltips();
    activateTooltips();
    if (!scrollToFirstError()) {
        // The player search sits above the form rather than inside it, so it
        // has to be looked up on the modal itself.
        let searchInput = modal._element.querySelector("#search-input");
        if (searchInput) {
            searchInput.select();
        } else if (modalForm) {
            let fields = modalForm.getElementsByClassName("form-control");
            if (fields.length > 0) {
                fields[0].select(); // If the modal contains a form, set focus on the first field
            }
        }
    }
}

window.addEventListener("modal_opened", function(event) {
    handleModalOpened(false);
});

window.addEventListener("static_modal_opened", function(event) {
    handleModalOpened(true);
});

window.addEventListener("close_modal", function(event) {
    closeModal()
});

var refreshRequested = false;

function requestRefresh() {
    refreshRequested = true;
}

/* Closing a modal can reload the page, which cancels a download the browser
   has not finished handing to the user: wait for the file, then close without
   the reload. */
async function downloadFileAndCloseModal(el, formId) {
    el.disabled = true;
    $('#please-wait').addClass('htmx-request');
    try {
        await downloadFile(el, formId);
    } finally {
        $('#please-wait').removeClass('htmx-request');
        el.disabled = false;
    }
    refreshRequested = false;
    closeModal();
}

/* Escape stops the page loading: in the keydown that closes a modal asking for
   a refresh, it would cancel the reload replacing the hide, and leave the
   modal open. */
window.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && refreshRequested && isModalOpened()) {
        event.preventDefault();
    }
}, true);

// Intercept Bootstrap modal hide
$(document).on('hide.bs.modal', function (e) {
    if (ignoreNextModalClose) {
        e.stopImmediatePropagation();
        e.preventDefault();
        ignoreNextModalClose = false;
    } else if (refreshRequested) {
        e.preventDefault();
        window.dispatchEvent(new CustomEvent('request_refresh'));
        refreshRequested = false;
    } else if (e.target.id === 'modal-wrapper') {
        // Bootstrap shows the modal as soon as its trigger is tapped, before
        // the new content arrives: until then the closing modal's buttons
        // would be shown again, and act on what that modal was about.
        $(e.target).children().attr('inert', '');
        // Closed before its content arrived, the modal would open again with it.
        if (modalLoadingOpener) {
            htmx.trigger(modalLoadingOpener, 'htmx:abort');
            modalLoadingOpener = null;
        }
    }
});

$(document).on('hidden.bs.modal', function (e) {
    if (e.target.id === 'modal-wrapper') {
        // The modal hides within the click on a closing button, before htmx
        // sends that button's request, which it drops once the button is gone.
        setTimeout(() => {
            e.target.innerHTML = document.getElementById('empty-modal-template').innerHTML;
        });
    }
});

last_url = '';

function preparePrintModal(print_document_id, tournament_id, print_round) {
    if (last_url !== window.location.href) {
        default_print_document_id = print_document_id || '';
        last_url = window.location.href;
    }
    default_print_tournament_id = tournament_id || '';
    default_print_round = print_round || '';
}

function triggerModalInitEvent(selector, event='change', params=[]) {
    // When a modal is swapped, the JS events are triggered on previous elements
    // Send the event again after the modal's been swapped to ensure triggering it on the correct element
    $(selector).trigger(event, params);
    setTimeout(() => $(selector).trigger(event, params), 100)
}

/* A page reached with ?open_modal=<path> opens that modal of the application
   once loaded, for a page left from a modal (to sign in to a site, for
   instance) and come back to. The parameter is taken out of the address, so
   that reloading the page does not open the modal again. */
window.addEventListener('DOMContentLoaded', () => {
    const url = new URL(window.location.href);
    const modalPath = url.searchParams.get('open_modal');
    if (modalPath === null) {
        return;
    }
    url.searchParams.delete('open_modal');
    window.history.replaceState(window.history.state, '', url.toString());
    if (modalPath.startsWith('/') && !modalPath.startsWith('//')) {
        htmx.ajax('GET', modalPath, {target: 'body'});
    }
});
