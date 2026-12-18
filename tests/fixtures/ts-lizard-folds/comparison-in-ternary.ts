function page(items: number[], cursor: number) {
  const end = cursor + 10;
  return {
    items: items.slice(cursor, end).map((n) => format(n)),
    nextCursor: end < items.length ? end : null,
  };
}
function subtreeIds(a: number) {
  if (a) { return 1; }
  return 2;
}
function format(b: number) {
  if (b) { return 1; }
  return 3;
}
