import { UAParser } from 'ua-parser-js';

const { browser } = UAParser(navigator.userAgent);

const isSafari = () => {
  return browser.name === 'Safari';
};

export const isTouchEnabledDevice = () => {
  return (
    'ontouchstart' in window ||
    navigator.maxTouchPoints > 0 ||
    navigator.msMaxTouchPoints > 0
  );
};

export const isDesktopMacOSWithSafari = () => {
  return isSafari() && !isTouchEnabledDevice();
};
