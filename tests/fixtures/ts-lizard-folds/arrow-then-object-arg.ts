class W {
  apply(tx: number) {
    return this.db.transaction((tx) => this.applyInUnitOfWork(tx), { isolationLevel: 'serializable' });
  }
  second(a: number) {
    if (a) { return 1; }
    return 2;
  }
  third(b: number) {
    if (b) { return 1; }
    return 3;
  }
}
