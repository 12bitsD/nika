function mergeDrafts(failed, current) {
  if (!failed || current.trim() === failed) {
    return current || failed;
  }
  return current.trim() ? failed + '\n' + current : failed;
}

function takeDraft(map, key) {
  const value = map.get(key) || '';
  map.delete(key);
  return value;
}

function syncDraft({ map, key, value }) {
  if (value) {
    map.set(key, value);
  } else {
    map.delete(key);
  }
}

export class ComposerDrafts {
  constructor(initialThread) {
    this.viewThread = initialThread;
    this.primed = false;
    this.saved = new Map();
    this.failed = new Map();
  }

  primeNext(currentValue) {
    syncDraft({ map: this.saved, key: this.viewThread, value: currentValue });
    this.primed = true;
  }

  switchTo(threadKey, currentValue) {
    let next = currentValue;
    if (this.primed) {
      this.primed = false;
    } else if (this.viewThread !== threadKey) {
      syncDraft({ map: this.saved, key: this.viewThread, value: next });
      next = takeDraft(this.saved, threadKey);
    }
    this.viewThread = threadKey;
    return mergeDrafts(takeDraft(this.failed, threadKey), next);
  }

  recordFailure({ threadKey, text, isActive, currentValue }) {
    if (!text) {
      return null;
    }
    if (isActive) {
      this.failed.delete(threadKey);
      return mergeDrafts(text, currentValue);
    }
    const prior = this.failed.get(threadKey) || '';
    this.failed.set(threadKey, mergeDrafts(text, prior));
    return null;
  }
}
