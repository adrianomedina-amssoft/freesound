import { getCookie, setCookie } from '../utils/cookies';
import { showToastNoTimeout, dismissToast } from './toast';

const cookieConsentValue = getCookie('cookieConsent');
const notice = document.getElementById('cookie-notice');
if (notice && cookieConsentValue !== 'yes') {
  showToastNoTimeout(notice.innerHTML, false);

  document
    .getElementById('cookieConsentButton')
    .addEventListener('click', () => {
      setCookie('cookieConsent', 'yes', 360);
      dismissToast();
    });
}
