/* The slider screens: the images of a slider, one after the other or several at
   a time. A screen is drawn again when anything changes in its event: what a
   slider shows lives here, outside the page, and carries on from where it
   was. */

/* The order the images are shown in, as one sequence whatever the number of
   images shown at a time. */
class SliderSequence {
    constructor(images = [], random = false) {
        this.history = [];
        this.failed = new Set();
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

    /* Tells the images shown. */
    show(images) {
        this.history = [...this.history, ...images].slice(-Math.max(1, this.images.length));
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

const sliderScreen = {
    id: null,
    element: null,
    sequence: null,
    shown: [],
    shownAt: 0,
    timeout: null,
    // Tells the images being loaded for a slider since replaced.
    run: 0,
};

/* Whether the browser can show an image, once it has loaded it. */
function loadSliderImage(url) {
    const image = new Image();
    image.src = url;
    return image.decode().then(() => image, () => (
        // Some drawings are shown without being decoded beforehand.
        image.complete && image.naturalWidth ? image : null
    ));
}

/* The next images to show, loaded: an image that does not load is skipped. */
async function loadNextSliderImages(sequence, count) {
    const next = [];
    while (next.length < count) {
        const url = sequence.next(next.map((image) => image.url));
        if (url === null) {
            break;
        }
        const element = await loadSliderImage(url);
        if (element) {
            // The element keeps the image in memory until it is shown.
            next.push({url, element});
        } else {
            sequence.failed.add(url);
        }
    }
    if (!next.length) {
        // The network may come back: every image is tried again.
        sequence.failed.clear();
    }
    return next;
}

/* How the new images come in, and the previous ones leave, by transition. */
const sliderTransitions = {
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
const SLIDER_TRANSITION_DURATION = 1000;

/* Shows images of the slider `settings` in place of the previous ones, if any,
   with a transition when one is given. */
function drawSliderImages(element, images, settings, transition = null) {
    const cells = images.map(({url}) => {
        const cell = document.createElement('div');
        cell.className = 'slider-cell';
        cell.classList.toggle('blurred-image-background', settings.blurred);
        cell.style.backgroundColor = settings.colors[settings.images.indexOf(url)];
        cell.style.setProperty('--screen-image', `url(${JSON.stringify(url)})`);
        cell.dataset.image = url;
        return cell;
    });
    const layer = document.createElement('div');
    layer.className = 'slider-layer';
    layer.append(...cells);
    // No room is left for the images that a short slider does not have.
    const columns = Math.min(settings.columns, cells.length);
    layer.style.setProperty('--slider-columns', columns);
    layer.style.setProperty('--slider-rows', Math.ceil(cells.length / columns));
    const previous = element.lastElementChild;
    const frames = sliderTransitions[transition];
    if (!previous || !frames) {
        element.replaceChildren(layer);
        return;
    }
    // The images are still for half of their time at least.
    const options = {
        duration: Math.min(SLIDER_TRANSITION_DURATION, settings.delay * 500),
        easing: 'ease-in-out',
        fill: 'both',
    };
    element.replaceChildren(previous, layer);
    if (frames.leave) {
        previous.animate(frames.leave, options);
    }
    const animation = layer.animate(frames.enter, options);
    animation.onfinish = () => {
        previous.remove();
        // An animation kept by its images would keep all the previous ones.
        animation.onfinish = null;
        animation.cancel();
    };
}

/* Keeps a slider below the bar of its menu, which may take several lines. */
function placeSliderBelowMenu(element) {
    const bar = document.querySelector('#top-nav-wrapper.with-menu');
    if (!bar) {
        return;
    }
    const observer = new ResizeObserver(() => {
        if (element.isConnected) {
            element.style.setProperty('--menu-height', `${bar.getBoundingClientRect().height}px`);
        } else {
            observer.disconnect();
        }
    });
    observer.observe(bar);
}

/* Shows the slider of `element`, or carries on with it when it is the one
   already shown. */
function startSlider(element) {
    const settings = JSON.parse(element.dataset.slider);
    const {id, images, delay, random, rows, columns, transition} = settings;
    const state = sliderScreen;
    const run = ++state.run;
    const clock = document.querySelector('#top-nav-wrapper:not(.with-menu) #timer-clock');
    if (clock) {
        // The clock is laid on the background of the slider, black or not.
        clock.style.color = timer_ink(getComputedStyle(element).backgroundColor);
    }
    clearTimeout(state.timeout);
    if (state.id === id && state.sequence) {
        state.sequence.configure(images, random);
        state.sequence.failed.clear();
    } else {
        state.id = id;
        state.sequence = new SliderSequence(images, random);
        state.shown = [];
        state.shownAt = 0;
    }
    state.element = element;
    placeSliderBelowMenu(element);
    const count = Math.min(rows * columns, images.length);
    if (!count) {
        return;
    }
    const running = () => state.run === run && state.element.isConnected;
    if (state.shown.length === count && state.shown.every(({url}) => images.includes(url))) {
        drawSliderImages(element, state.shown, settings);
    } else {
        state.shown = [];
    }
    const turn = async () => {
        const next = await loadNextSliderImages(state.sequence, count);
        if (!running()) {
            return;
        }
        const wait = state.shown.length
            ? Math.max(0, state.shownAt + delay * 1000 - performance.now()) : 0;
        state.timeout = setTimeout(() => {
            if (!running()) {
                return;
            }
            if (next.length) {
                drawSliderImages(element, next, settings, transition);
                state.sequence.show(next.map(({url}) => url));
                state.shown = next;
            }
            state.shownAt = performance.now();
            if (next.length && images.length <= count) {
                // All the images are shown: there is nothing to turn to.
                return;
            }
            if (next.length) {
                turn();
            } else {
                state.timeout = setTimeout(turn, delay * 1000);
            }
        }, wait);
    };
    if (state.shown.length && images.length <= count) {
        return;
    }
    turn();
}
