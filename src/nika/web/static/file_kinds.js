const IMAGE_EXTS = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp']);
const DOC_EXTS = new Set([
  '.html',
  '.htm',
  '.svg',
  '.md',
  '.markdown',
  '.mmd',
  '.mermaid',
]);

export function extOf(path) {
  const name = String(path || '').toLowerCase();
  const dot = name.lastIndexOf('.');
  return dot >= 0 ? name.slice(dot) : '';
}

export function kindForPath(path) {
  const ext = extOf(path);
  if (IMAGE_EXTS.has(ext)) {
    return 'image';
  }
  if (ext === '.html' || ext === '.htm') {
    return 'html';
  }
  if (ext === '.md' || ext === '.markdown') {
    return 'markdown';
  }
  if (ext === '.svg') {
    return 'svg';
  }
  if (ext === '.mmd' || ext === '.mermaid') {
    return 'mermaid';
  }
  return 'snippet';
}

export function isImagePath(path) {
  return kindForPath(path) === 'image';
}

export function isPreviewablePath(path) {
  const ext = extOf(path);
  return IMAGE_EXTS.has(ext) || DOC_EXTS.has(ext);
}

export function isDocArtifactPath(path) {
  return isPreviewablePath(path);
}
