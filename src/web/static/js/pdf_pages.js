/* The pages of a PDF document shown by an image screen, one or several at a time,
   and the arrows that lead from one column of pages to the next. The pages fill
   the columns one after the other, from top to bottom. Uses slideshow.js to load
   the pages. */

const PDF_SLIDE_DURATION = 400;

/* The first page shown, which the refreshes of the screen leave alone. */
let pdfPageShown = {document: null, image: null};

function startPdfPages(element) {
    const settings = JSON.parse(element.dataset.pages);
    const {images, colors, blurred, rows, columns} = settings;
    // The grid is that asked for, even when a short document does not fill it.
    const count = rows * columns;
    // The arrows move on by a column: the last one may not be full.
    const last = Math.max(0, Math.ceil(images.length / rows) - columns) * rows;
    const previous = document.querySelector('.image-screen-arrow.start-0');
    const next = document.querySelector('.image-screen-arrow.end-0');
    const known = pdfPageShown.document === settings.document
        ? images.indexOf(pdfPageShown.image) : 0;
    // The first page shown is always at the top of a column.
    let index = Math.min(last, Math.floor(Math.max(0, known) / rows) * rows);
    let drawn = index;
    let run = 0;
    let animation = null;
    // The elements keep the pages in memory.
    let loaded = [];

    const cell = (position) => {
        const page = document.createElement('div');
        page.className = 'slideshow-cell';
        page.classList.toggle('blurred-image-background', blurred);
        page.style.backgroundColor = colors[position];
        page.style.setProperty('--screen-image', `url(${JSON.stringify(images[position])})`);
        page.dataset.image = images[position];
        return page;
    };
    /* Draws the pages shown from `first` on, followed by the `more` pages that
       come after them. */
    const draw = (first, more = 0) => {
        const strip = document.createElement('div');
        strip.className = 'pdf-strip';
        strip.style.setProperty('--pdf-rows', rows);
        strip.style.setProperty('--pdf-columns', columns);
        const end = Math.min(first + count + more, images.length);
        for (let position = first; position < end; position++) {
            strip.append(cell(position));
        }
        element.replaceChildren(strip);
        return strip;
    };
    /* Slides the columns from the pages drawn to those to show. */
    const slide = () => {
        animation?.cancel();
        const distance = Math.abs(index - drawn);
        const strip = draw(Math.min(index, drawn), distance);
        const away = {transform: `translateX(${-100 * distance / count}%)`};
        const frames = index > drawn ? [{transform: 'none'}, away] : [away, {transform: 'none'}];
        drawn = index;
        animation = strip.animate(
            frames, {duration: PDF_SLIDE_DURATION, easing: 'ease-in-out', fill: 'both'},
        );
        animation.onfinish = () => draw(drawn);
    };
    const tell = () => {
        pdfPageShown = {document: settings.document, image: images[index]};
        if (previous && next) {
            previous.disabled = index === 0;
            next.disabled = index === last;
        }
    };
    /* The pages shown, and those on both sides, ready for the arrows. */
    const loadPages = async () => {
        const shown = images.slice(index, index + count);
        const elements = await Promise.all(shown.map(loadSlideshowImage));
        const near = [
            ...images.slice(Math.max(0, index - rows), index),
            ...images.slice(index + count, index + count + rows),
        ];
        return () => {
            loaded = elements;
            Promise.all(near.map(loadSlideshowImage)).then((others) => loaded.push(...others));
        };
    };
    const move = async (step) => {
        index = Math.min(last, Math.max(0, index + step));
        tell();
        const current = ++run;
        const keep = await loadPages();
        if (current === run && element.isConnected) {
            keep();
            if (index !== drawn) {
                slide();
            }
        }
    };
    if (previous && next) {
        previous.onclick = () => move(-rows);
        next.onclick = () => move(rows);
    }
    draw(index);
    move(0);
}
