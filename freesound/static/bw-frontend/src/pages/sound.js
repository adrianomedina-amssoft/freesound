import './page-polyfills';
import { showToast } from '../components/toast';
import { playAtTime } from '../components/player/utils';
import { handleGenericModalWithForm, dismissModal } from '../components/modal';

const toggleEmbedCodeElement = document.getElementById('toggle-embed-code');
const toggleShareLinkElement = document.getElementById('toggle-share-link');
const embedLinksElement = document.getElementById('embed-links');
const embedCodeElement = document.getElementById('embed-code');
const smallEmbedImageElement = document.getElementById('small-embed-image');
const mediumEmbedImageElement = document.getElementById('medium-embed-image');
const largeEmbedImageElement = document.getElementById('large-embed-image');
const shareLinkElement = document.getElementById('share-link');
const urlParams = new URLSearchParams(window.location.search);


const copyFromInputElement = inputElement => {
  inputElement.select();
  inputElement.setSelectionRange(0, 99999);
  document.execCommand('copy');
  document.getSelection().removeAllRanges();
};

const copyShareUrlToClipboard = useFileURL => {
  var shareLinkInputElement = shareLinkElement.getElementsByTagName('input')[0];
  if (useFileURL) {
    shareLinkInputElement.value = shareLinkElement.dataset.staticFileUrl;
  } else {
    shareLinkInputElement.value = shareLinkElement.dataset.soundPageUrl;
  }
  copyFromInputElement(shareLinkInputElement);
  showToast((window.gettext || (message => message))("Sound URL copied to the clipboard"));
};

const toggleEmbedCode = () => {
  if (embedLinksElement.style.display === 'none') {
    embedLinksElement.style.display = 'block';
  } else {
    embedLinksElement.style.display = 'none';
  }

  if (shareLinkElement.style.display !== 'none') {
    shareLinkElement.style.display = 'none';
  }
};

const toggleShareLink = evt => {
  if (shareLinkElement.style.display === 'none') {
    shareLinkElement.style.display = 'block';
    const useFileURL = evt.altKey;
    copyShareUrlToClipboard(useFileURL);
  } else {
    shareLinkElement.style.display = 'none';
  }

  if (embedLinksElement.style.display !== 'none') {
    embedLinksElement.style.display = 'none';
  }
};

toggleEmbedCodeElement.addEventListener('click', toggleEmbedCode);
toggleShareLinkElement.addEventListener('click', evt => toggleShareLink(evt));

const generateEmbedCode = size => {
  var sizes = embedCodeElement.dataset['size' + size].split(',');
  var urlTemplate = embedCodeElement.dataset.iframeUrlTemplate;
  var embedText =
    '<iframe frameborder="0" scrolling="no" src="' +
    urlTemplate +
    '" width="WIDTH" height="HEIGHT"></iframe>';
  embedText = embedText.replace('SIZE', size.toLowerCase());
  embedText = embedText.replace('WIDTH', sizes[0]);
  embedText = embedText.replace('HEIGHT', sizes[1]);
  embedCodeElement.value = embedText;
};

smallEmbedImageElement.addEventListener('click', () =>
  generateEmbedCode('Small')
);
mediumEmbedImageElement.addEventListener('click', () =>
  generateEmbedCode('Medium')
);
largeEmbedImageElement.addEventListener('click', () =>
  generateEmbedCode('Large')
);

embedLinksElement.style.display = 'none';
shareLinkElement.style.display = 'none';

// Transform time marks in sound description and comments into playable timestamps
const audioElement = document.getElementsByTagName('audio')[0];

const findTimeLinksAndAddEventListeners = element => {
  // Replace timestamps of pattern #m:ss (e.g. #0:36) for anchor with a specific class and play icon
  const playIconHtml =
    '<span class="bw-icon-play" style="font-size:70%"></span>';
  element.innerHTML = element.innerHTML.replaceAll(
    /#\d+:\d+/g,
    '<a class="play-at-time" href="javascript:void(0);">' +
      playIconHtml +
      '$&</a>'
  );
  element.innerHTML = element.innerHTML.replaceAll(
    playIconHtml + '#',
    playIconHtml
  );
  // Add listener events to each of the created anchors
  [...element.getElementsByClassName('play-at-time')].forEach(playAyTimeElement => {
    playAyTimeElement.addEventListener('click', e => {
      if (!e.altKey) {
        const seconds =
          parseInt(playAyTimeElement.innerText.split(':')[0], 10) * 60 +
          parseInt(playAyTimeElement.innerText.split(':')[1], 10);
        playAtTime(audioElement, seconds);
      } else {
        audioElement.pause();
      }
    });
  });
};

const soundDescriptionElement = document.getElementById(
  'soundDescriptionSection'
);
const soundCommentsSection = document.getElementById('soundCommentsSection');
const soundCommentElements = [...soundCommentsSection.getElementsByTagName('p')];

soundCommentElements.forEach(element => {
  findTimeLinksAndAddEventListeners(element);
});

findTimeLinksAndAddEventListeners(soundDescriptionElement);

// Open flag sound modal if activation parameter is passed
const flagSoundButton = [
  ...document.querySelectorAll('[data-toggle^="flag-sound-modal"]'),
][0];
const flagSoundModalActivationParam =
  flagSoundButton.dataset.modalActivationParam;
const flagSoundModalParamValue = urlParams.get(flagSoundModalActivationParam);

const handleFlagSoundModal = () => {
  handleGenericModalWithForm(
    flagSoundButton.dataset.modalContentUrl,
    undefined,
    undefined,
    (_req, data) => {
      if (data?.success !== true) return false;
      showToast((window.gettext || (message => message))("Sound flagged successfully!"));
    },
    undefined,
    undefined
  );
};

if (flagSoundModalParamValue) {
  handleFlagSoundModal();
}
flagSoundButton.addEventListener('click', evt => {
  handleFlagSoundModal();
});

// Attribution modal
const handleAttributionModal = modalContainer => {
  const selectElement = modalContainer.getElementsByTagName('select')[0];
  const textArea = modalContainer.getElementsByTagName('textarea')[0];
  textArea.value = selectElement.value;
  selectElement.addEventListener('change', () => {
    textArea.value = selectElement.value;
  });

  const buttons = modalContainer.getElementsByTagName('button');
  const copyButton = buttons[buttons.length - 1];
  copyButton.addEventListener('click', () => {
    copyFromInputElement(textArea);
    showToast((window.gettext || (message => message))("Attribution text copied to the clipboard"));
    dismissModal(modalContainer.id);
  });
};

document.addEventListener('modalLoaded', evt => {
  if (evt.detail.modalContainer.id === 'soundAttributionModal') {
    handleAttributionModal(evt.detail.modalContainer);
  }
});
