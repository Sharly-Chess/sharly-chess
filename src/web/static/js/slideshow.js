/* The slideshow screens: the images of a slideshow, one after the other or
   several at a time. A screen is drawn again when anything changes in its
   event: what a slideshow shows lives here, outside the page, and carries on
   from where it was. */

/* The order the images are shown in, as one sequence whatever the number of
   images shown at a time. */
class SlideshowSequence {
    constructor(images = [], random = false) {
        this.history = [];
        this.failed = new Set();
        // The images shown together at random, to go back to them, and where the
        // slideshow is among them.
        this.pages = [];
        this.page = -1;
        this.configure(images, random);
    }

    configure(images, random) {
        this.images = images;
        this.random = random;
    }

    /* At random, an image only comes back once a quarter of the other images have
       been shown since. */
    get gap() {
        return Math.ceil(this.usable.length / 4);
    }

    get usable() {
        return this.images.filter((image) => !this.failed.has(image));
    }

    /* The image to show after those of `chosen`, which are to be shown at the
       same time, null when there is none. It only counts as shown once told to
       `show`: the screen may be drawn again before. */
    next(chosen = []) {
        const candidates = this.usable.filter((image) => !chosen.includes(image));
        if (!candidates.length) {
            return null;
        }
        const history = [...this.history, ...chosen];
        return this.random
            ? this.draw(candidates, history) : this.following(candidates, history);
    }

    /* Tells the images shown, after the previous ones or before them, and those of
       them that were not shown yet. */
    show(images, backwards, added) {
        this.history = [...this.history, ...added].slice(-Math.max(1, this.images.length));
        const page = this.page + (backwards ? -1 : 1);
        if (page < 0) {
            this.pages.unshift(images);
        } else {
            this.pages[page] = images;
        }
        const forgotten = Math.max(0, this.pages.length - 100);
        this.pages.splice(0, forgotten);
        this.page = Math.max(0, page - forgotten);
    }

    /* The `count` images shown before those of `shown`, `step` of them being
       others, or after them when the slideshow went back, null when they are to be
       chosen. */
    neighbours(shown, count, step, backwards) {
        if (this.random) {
            const page = this.pages[this.page + (backwards ? -1 : 1)];
            return page?.length === count && page.every((image) => this.images.includes(image))
                ? page : null;
        }
        const first = this.images.indexOf(shown[0]);
        if (!backwards || first < 0) {
            return null;
        }
        const length = this.images.length;
        return Array.from({length: count}, (_, index) => (
            this.images[(first - step + index + length) % length]
        ));
    }

    following(candidates, history) {
        const last = this.images.indexOf(history.at(-1));
        for (let step = 1; step <= this.images.length; step++) {
            const image = this.images[(last + step) % this.images.length];
            if (candidates.includes(image)) {
                return image;
            }
        }
        return candidates[0];
    }

    draw(candidates, history) {
        const recent = this.gap ? history.slice(-this.gap) : [];
        const allowed = candidates.filter((image) => !recent.includes(image));
        if (allowed.length) {
            return allowed[Math.floor(Math.random() * allowed.length)];
        }
        // The one shown the longest ago.
        return candidates.reduce((oldest, image) => (
            history.lastIndexOf(image) < history.lastIndexOf(oldest)
                ? image : oldest
        ));
    }
}

/* What a slideshow being shown is at. */
function newSlideshowState() {
    return {
        id: null,
        element: null,
        sequence: null,
        shown: [],
        shownAt: 0,
        timeout: null,
        // Tells the images being loaded for a slideshow since replaced.
        run: 0,
        // The bar showing the time left before the next images, if any.
        countdown: null,
        // Where the images asked for at once are, if any: 1 for the next ones,
        // -1 for the previous ones.
        step: 0,
    };
}
const slideshowScreen = newSlideshowState();
const slideshowPreview = newSlideshowState();

/* Whether the browser can show an image, once it has loaded it. */
function loadSlideshowImage(url) {
    const image = new Image();
    image.src = url;
    return image.decode().then(() => image, () => (
        // Some drawings are shown without being decoded beforehand.
        image.complete && image.naturalWidth ? image : null
    ));
}

/* The next images to show after those of `shown`, or the previous ones, loaded:
   `step` of them are others, and the rest stays. An image that does not load is
   skipped, and tried again when its turn comes back. */
async function loadNextSlideshowImages(sequence, count, step, shown, backwards) {
    sequence.failed.clear();
    const neighbours = sequence.neighbours(
        shown.map(({url}) => url), count, step, backwards,
    );
    if (neighbours) {
        const elements = await Promise.all(neighbours.map(loadSlideshowImage));
        if (elements.every(Boolean)) {
            return neighbours.map((url, index) => ({url, element: elements[index]}));
        }
    }
    const next = [];
    let kept = [];
    if (shown.length === count) {
        kept = backwards ? shown.slice(0, count - step) : shown.slice(step);
    }
    while (kept.length + next.length < count) {
        const url = sequence.next([...kept, ...next].map((image) => image.url));
        if (url === null) {
            break;
        }
        const element = await loadSlideshowImage(url);
        if (element) {
            // The element keeps the image in memory until it is shown.
            next.push({url, element});
        } else {
            sequence.failed.add(url);
        }
    }
    if (!next.length) {
        return [];
    }
    return backwards ? [...next, ...kept] : [...kept, ...next];
}

/* How the new images come in, and the previous ones leave, by transition. */
const slideshowTransitions = {
    fade: {
        enter: [{opacity: 0}, {opacity: 1}],
    },
    slide: {
        enter: [{transform: 'translateX(100%)'}, {transform: 'none'}],
        leave: [{transform: 'none'}, {transform: 'translateX(-100%)'}],
    },
    wipe: {
        enter: [{clipPath: 'inset(0 0 0 100%)'}, {clipPath: 'inset(0)'}],
    },
    zoom: {
        enter: [{opacity: 0, transform: 'scale(1.25)'}, {opacity: 1, transform: 'none'}],
    },
};
const SLIDESHOW_TRANSITION_DURATION = 1000;
/* How long an image missing on the screen waits to be tried again, at most. */
const SLIDESHOW_RETRY_DELAY = 5000;

/* Shows images of the slideshow `settings` in place of the previous ones, if any,
   with a transition when one is given. The images shifted by a column, to the left
   (1) or to the right (-1), move there, and only the others come in with it. */
function drawSlideshowImages(element, images, settings, transition = null, shift = 0) {
    const cells = images.map(({url}) => {
        const cell = document.createElement('div');
        cell.className = 'slideshow-cell';
        cell.classList.toggle('blurred-image-background', settings.blurred);
        cell.style.backgroundColor = settings.colors[settings.images.indexOf(url)];
        cell.style.setProperty('--screen-image', `url(${JSON.stringify(url)})`);
        cell.dataset.image = url;
        return cell;
    });
    const layer = document.createElement('div');
    layer.className = 'slideshow-layer';
    layer.append(...cells);
    // The grid is the one asked for, even with too few images to fill it:
    // changing its columns never changes its rows, nor the other way round.
    layer.style.setProperty('--slideshow-columns', settings.columns);
    layer.style.setProperty('--slideshow-rows', settings.rows);
    const previous = element.lastElementChild;
    const frames = slideshowTransitions[transition];
    if (!previous || !frames) {
        element.replaceChildren(layer);
        return;
    }
    // The images are still for half of their time at least.
    const options = {
        duration: settings.delay
            ? Math.min(SLIDESHOW_TRANSITION_DURATION, settings.delay * 500)
            : SLIDESHOW_TRANSITION_DURATION,
        easing: 'ease-in-out',
        fill: 'both',
    };
    element.replaceChildren(previous, layer);
    let {enter, leave} = frames;
    const animations = [];
    if (shift) {
        if (transition !== 'slide') {
            const others = shift > 0 ? cells.slice(-settings.rows) : cells.slice(0, settings.rows);
            animations.push(...others.map((cell) => cell.animate(enter, options)));
        }
        const column = 100 * shift / settings.columns;
        enter = [{transform: `translateX(${column}%)`}, {transform: 'none'}];
        leave = [{transform: 'none'}, {transform: `translateX(${-column}%)`}];
    }
    if (leave) {
        previous.animate(leave, options);
    }
    const animation = layer.animate(enter, options);
    animations.push(animation);
    animation.onfinish = () => {
        previous.remove();
        // An animation kept by its images would keep all the previous ones.
        animation.onfinish = null;
        animations.forEach((ended) => ended.cancel());
    };
}

/* Empties the bar of `state`, if any, until the next images are shown. */
function drawSlideshowCountdown(state, delay, turns) {
    const bar = state.countdown;
    if (!bar) {
        return;
    }
    bar.getAnimations().forEach((animation) => animation.cancel());
    bar.parentElement.classList.toggle('invisible', !turns);
    if (turns) {
        const duration = delay * 1000;
        const animation = bar.animate(
            [{transform: 'none'}, {transform: 'scaleX(0)'}], {duration, fill: 'forwards'},
        );
        animation.currentTime = Math.min(duration, performance.now() - state.shownAt);
    }
}

/* Keeps a slideshow below the bar of its menu, which may take several lines. */
function placeSlideshowBelowMenu(element) {
    const bar = document.querySelector('#top-nav-wrapper.with-menu');
    if (!bar) {
        return;
    }
    const observer = new ResizeObserver(() => {
        if (element.isConnected) {
            // For the images and for the buttons over them.
            element.parentElement.style.setProperty('--menu-height', `${bar.getBoundingClientRect().height}px`);
        } else {
            observer.disconnect();
        }
    });
    observer.observe(bar);
}

/* Shows the slideshow of the screen `element`. */
function startSlideshow(element) {
    const clock = document.querySelector('#top-nav-wrapper:not(.with-menu) #timer-clock');
    if (clock) {
        // The clock is laid on the background of the slideshow, black or not.
        clock.style.color = timer_ink(getComputedStyle(element).backgroundColor);
    }
    placeSlideshowBelowMenu(element);
    const settings = JSON.parse(element.dataset.slideshow);
    const navigation = document.getElementById('slideshow-navigation');
    // There is nothing to go to when all the images are shown.
    navigation?.classList.toggle('d-none', settings.images.length <= settings.rows * settings.columns);
    navigation?.querySelectorAll('button').forEach((button) => {
        button.onclick = () => {
            slideshowScreen.step = Number(button.dataset.step);
            playSlideshow(element, settings, slideshowScreen);
        };
    });
    playSlideshow(element, settings, slideshowScreen);
}

/* Shows a slideshow in `element`, or carries on with it when it is the one `state`
   is at. Without a delay, the images only change when asked to. */
function playSlideshow(element, settings, state) {
    const {id, images, delay, random, rows, columns, transition, columnsTransition} = settings;
    const run = ++state.run;
    clearTimeout(state.timeout);
    if (state.id === id && state.sequence) {
        state.sequence.configure(images, random);
    } else {
        state.id = id;
        state.sequence = new SlideshowSequence(images, random);
        state.shown = [];
        state.shownAt = 0;
    }
    state.element = element;
    const count = Math.min(rows * columns, images.length);
    if (!count) {
        return;
    }
    // Only the images of a column change, or all of them.
    const shifting = columnsTransition === 'shift' && columns > 1 && images.length > count;
    const step = shifting ? rows : count;
    const running = () => state.run === run && state.element.isConnected;
    if (state.shown.length === count && state.shown.every(({url}) => images.includes(url))) {
        drawSlideshowImages(element, state.shown, settings);
    } else {
        state.shown = [];
    }
    const countDown = () => drawSlideshowCountdown(
        state, delay, delay > 0 && state.shown.length > 0 && images.length > count,
    );
    countDown();
    // All the images are to be shown at once, but some did not load.
    const incomplete = () => images.length <= count && state.shown.length < images.length;
    const turn = async () => {
        const backwards = state.step < 0;
        const next = await loadNextSlideshowImages(
            state.sequence, count, step, state.shown, backwards,
        );
        if (!running()) {
            return;
        }
        const wait = state.shown.length && !state.step && !incomplete()
            ? Math.max(0, state.shownAt + delay * 1000 - performance.now()) : 0;
        state.timeout = setTimeout(() => {
            if (!running()) {
                return;
            }
            if (next.length && !(incomplete() && next.length <= state.shown.length)) {
                const urls = next.map(({url}) => url);
                const shown = state.shown.map(({url}) => url);
                const [left, right] = backwards ? [urls, shown] : [shown, urls];
                const shifted = shifting && shown.length === count && urls.length === count
                    && left.slice(step).every((url, index) => url === right[index]);
                drawSlideshowImages(
                    element, next, settings, transition, shifted ? (backwards ? -1 : 1) : 0,
                );
                state.sequence.show(
                    urls, backwards, shifted ? urls.filter((url) => !shown.includes(url)) : urls,
                );
                state.shown = next;
                state.step = 0;
            }
            state.shownAt = performance.now();
            countDown();
            if (state.shown.length === images.length && images.length <= count) {
                // All the images are shown: there is nothing to turn to.
                return;
            }
            if (!next.length || incomplete()) {
                state.timeout = setTimeout(
                    turn, Math.min(delay * 1000 || Infinity, SLIDESHOW_RETRY_DELAY),
                );
            } else if (delay) {
                turn();
            }
        }, wait);
    };
    if (images.length <= count) {
        state.step = 0;
    }
    if (state.shown.length && (images.length <= count || (!delay && !state.step))) {
        return;
    }
    turn();
}

/* The number in a field being typed, which may not be one yet. */
function slideshowNumber({value, min, max}, otherwise) {
    return value && value >= Number(min) && value <= Number(max) ? Math.floor(value) : otherwise;
}

/* Gives the preview of `stage` the format chosen, which the browser remembers. */
function followSlideshowFormat(stage) {
    const format = stage.querySelector('[name="slideshow_format"]');
    const show = () => {
        sessionStorage.setItem('slideshow-format', format.value);
        stage.querySelector('.slideshow-preview').style.setProperty('--slideshow-format', format.value);
    };
    const chosen = sessionStorage.getItem('slideshow-format');
    if (Array.from(format.options).some((option) => option.value === chosen)) {
        $(format).val(chosen).trigger('change.select2');
    }
    // The selects only tell their changes to jQuery.
    $(format).off('.slideshow').on('change.slideshow', show);
    show();
}

/* Plays the slideshow being edited, or the one of the screen being edited, the way
   the fields of the form say, before they are saved. */
function previewSlideshow() {
    const stage = document.querySelector('.slideshow-background-stage');
    const screen = stage?.querySelector('.slideshow-preview-screen');
    const format = stage?.querySelector('[name="slideshow_format"]');
    const form = stage?.querySelector('[name="slideshow_transition"]')?.form;
    if (!screen || !format || !form) {
        return;
    }
    const {id, images} = JSON.parse(document.getElementById('slideshow-preview-images').dataset.slideshow);
    slideshowPreview.countdown = stage.querySelector('.slideshow-preview-countdown > div');
    const buttons = stage.querySelectorAll('.slideshow-preview-navigation button');
    let transitions = null;
    const play = () => {
        const fields = form.elements;
        const background = fields.slideshow_background.value;
        const color = fields.background_color.value;
        const transition = fields.slideshow_transition.value;
        const columnsTransition = fields.slideshow_columns_transition.value;
        const chosen = `${transition} ${columnsTransition}`;
        if (transitions !== null && transitions !== chosen) {
            // Shows the transition chosen at once.
            slideshowPreview.step = 1;
        }
        transitions = chosen;
        screen.style.backgroundColor = color;
        const rows = number(fields.slideshow_rows, 1);
        const columns = number(fields.slideshow_columns, 1);
        buttons.forEach((button) => {
            button.disabled = images.length <= rows * columns;
        });
        playSlideshow(screen, {
            id,
            transition,
            columnsTransition,
            images: images.map((image) => image.url),
            colors: images.map((image) => (background === 'images' && image.color) || color),
            blurred: background === 'blur',
            delay: slideshowNumber(fields.slideshow_delay, 15),
            random: fields.slideshow_random.checked,
            rows: slideshowNumber(fields.slideshow_rows, 1),
            columns: slideshowNumber(fields.slideshow_columns, 1),
        }, slideshowPreview);
    };
    buttons.forEach((button) => {
        button.onclick = () => {
            slideshowPreview.step = Number(button.dataset.step);
            play();
        };
    });
    const show = () => {
        sessionStorage.setItem('slideshow-format', format.value);
        stage.querySelector('.slideshow-preview').style.setProperty('--slideshow-format', format.value);
    };
    const chosen = sessionStorage.getItem('slideshow-format');
    if (Array.from(format.options).some((option) => option.value === chosen)) {
        $(format).val(chosen).trigger('change.select2');
    }
    // The images are sent back without the fields, which are listened to once.
    // The selects only tell their changes to jQuery.
    $(form).off('.slideshow').on('input.slideshow change.slideshow', play);
    followSlideshowFormat(stage);
    show();
    play();
}
