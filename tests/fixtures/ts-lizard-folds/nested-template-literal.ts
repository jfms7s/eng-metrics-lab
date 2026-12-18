function check(missing: string[]) {
  throw new Error(`missing: ${missing.map((m) => `'${m}'`).join(', ')} here`);
}
function after(a: number) {
  if (a) { return 1; }
  return 2;
}
function after2(a: number) {
  if (a) { return 1; }
  return 2;
}
