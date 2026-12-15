const form = document.querySelector('#upload-form');
const zip = document.querySelector('[data-vs-import]');
const size = file => (file.size / 1e6).toLocaleString(document.documentElement.lang, {maximumFractionDigits: 3}) + ' MB';
const find = selector => form.querySelector(selector);
const input = find('input[type=file]');
const list = find('[data-list]');
const send = find('[type=submit]');
const abort = find('[data-abort]');
const status = find('[role=status]');
const progress = find('progress');
const labels = form.dataset;
const extensions = labels.ext.split(',');
let queue = [];
let active;

function render() {
  list.hidden = !queue.length;
  list.replaceChildren();
  for (const file of queue) {
    const row = document.createElement('li');
    row.textContent = file.name + ' · ' + size(file);
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.textContent = '×';
    remove.disabled = !!active;
    remove.setAttribute('aria-label', labels.remove + ' ' + file.name);
    remove.onclick = () => {
      queue = queue.filter(item => item !== file);
      status.textContent = '';
      render();
    };
    row.append(remove);
    list.append(row);
  }
  find('[data-count]').textContent = queue.length + ' · ' + size({size: queue.reduce((n, f) => n + f.size, 0)});
  input.disabled = !!active;
  send.disabled = !!active || !queue.length;
  abort.hidden = progress.hidden = !active;
}

input.onchange = () => {
  const errors = [];
  let total = queue.reduce((n, f) => n + f.size, 0);
  for (const file of input.files) {
    let error;
    if (!file.size || !extensions.includes(file.name.split('.').pop().toLowerCase()) || !file.name.includes('.')) error = labels.format;
    else if (file.size > Number(labels.max)) error = labels.large;
    else if (queue.some(f => f.name.toLowerCase() === file.name.toLowerCase())) error = labels.duplicate;
    else if (total + file.size >= Number(labels.limit)) error = labels.batch;
    if (error) errors.push(file.name + ' — ' + error);
    else {
      queue.push(file);
      total += file.size;
    }
  }
  input.value = '';
  status.textContent = errors.join('\n');
  render();
};

const picker = document.querySelector('[data-picker]');
const area = picker.closest('.drop');
const feedback = document.querySelector('[data-selection]');
function selectFiles(files) {
  feedback.textContent = '';
  if (!files.length) return;
  const packed = Array.from(files).some(file => /\.(zip|rar|7z)$/i.test(file.name));
  if (packed && (!zip || files.length !== 1)) {
    feedback.textContent = zip ? labels.mixed : labels.format;
    return;
  }
  const target = packed ? zip.querySelector('input[type=file]') : input;
  if (target.disabled) {
    feedback.textContent = labels.busy;
    return;
  }
  // Resetting the picker also clears its live FileList. Keep an independent list for submit.
  const selection = new DataTransfer();
  for (const file of files) selection.items.add(file);
  target.files = selection.files;
  target.dispatchEvent(new Event('change', {bubbles: true}));
}
picker.onchange = () => {
  selectFiles(picker.files);
  picker.value = '';
};
area.ondragover = event => {
  event.preventDefault();
  area.classList.add('over');
};
area.ondragleave = () => area.classList.remove('over');
area.ondrop = event => {
  event.preventDefault();
  area.classList.remove('over');
  selectFiles(event.dataTransfer.files);
};

form.onsubmit = event => {
  event.preventDefault();
  if (active || !queue.length) return;
  const data = new FormData();
  data.append('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
  queue.forEach(file => data.append('files', file));
  const request = active = new XMLHttpRequest();
  request.open('POST', form.action);
  request.setRequestHeader('Accept', 'application/json');
  request.responseType = 'json';
  progress.value = 0;
  status.textContent = '0%';
  render();
  request.upload.onprogress = e => {
    if (e.lengthComputable) {
      progress.value = Math.floor(100 * e.loaded / e.total);
      status.textContent = progress.value + '%';
    }
  };
  request.onload = () => {
    const response = request.response;
    if (!Array.isArray(response?.uploaded)) {
      status.textContent = response?.error || (request.status === 413 ? labels.batch : labels.failed);
      return;
    }
    queue = queue.filter(file => !response.uploaded.includes(file.name));
    status.textContent = [labels.done + ': ' + response.uploaded.length, ...response.errors].join('\n');
  };
  request.onerror = () => { status.textContent = labels.failed; };
  request.onabort = () => { status.textContent = labels.stop; };
  request.onloadend = () => { active = null; render(); };
  abort.onclick = () => request.abort();
  request.send(data);
};
render();
