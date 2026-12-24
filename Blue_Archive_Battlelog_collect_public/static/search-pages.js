function requestedPage() {
  const page = Number(new URL(location.href).searchParams.get("page"));
  return Number.isSafeInteger(page) && page >= 1 ? page : 1;
}

function showPageLinks({page, pages, total, page_size}) {
  if (!total) return;
  const section = document.getElementById("searchResultsSection");
  const first = (page - 1) * page_size + 1;
  const last = Math.min(page * page_size, total);
  section.querySelector(".search-result-title").textContent =
    pages > 1 ? `検索結果　${first}〜${last}件 / 全${total}件` : `検索結果　${total}件`;
  if (pages <= 1) return;

  function link(number, text) {
    const url = new URL(location.href);
    url.searchParams.set("page", number);
    url.hash = "searchResultsSection";
    const anchor = document.createElement("a");
    anchor.href = url.href;
    anchor.textContent = text;
    if (number === page) anchor.setAttribute("aria-current", "page");
    return anchor;
  }

  const nav = document.createElement("nav");
  nav.className = "search-pages";
  nav.setAttribute("aria-label", "検索結果のページ");
  if (page > 1) nav.append(link(page - 1, "前へ"));
  const numbers = new Set([1, page - 1, page, page + 1, pages]);
  let previous = 0;
  for (const number of numbers) {
    if (number < 1 || number > pages) continue;
    if (number > previous + 1) nav.append("…");
    nav.append(link(number, String(number)));
    previous = number;
  }
  if (page < pages) nav.append(link(page + 1, "次へ"));
  const results = document.getElementById("searchResults");
  results.before(nav);
  results.after(nav.cloneNode(true));
  if (location.hash === "#searchResultsSection") section.scrollIntoView();
}
