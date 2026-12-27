const PAGE = 1123; // A4 height at 794px width
const TOP = 30;    // breathing room at the top of a new page

/** Push any bullet or paragraph that straddles an A4 page boundary onto the next
 *  page. Same rules as the script embedded in the templates, for frames that are
 *  not allowed to run scripts. */
export function paginate(doc: Document): void {
  const topOf = (el: HTMLElement) => {
    let top = 0;
    for (let e: HTMLElement | null = el; e; e = e.offsetParent as HTMLElement | null) top += e.offsetTop;
    return top;
  };
  doc.querySelectorAll<HTMLElement>("li, .prose").forEach((el) => {
    const h = el.offsetHeight;
    if (h >= PAGE - TOP) return; // taller than a page — cannot avoid
    const top = topOf(el);
    const startPage = Math.floor(top / PAGE);
    if (Math.floor((top + h - 1) / PAGE) > startPage) {
      const margin = parseFloat(doc.defaultView!.getComputedStyle(el).marginTop) || 0;
      el.style.marginTop = `${margin + (startPage + 1) * PAGE - top + TOP}px`;
    }
  });
}
