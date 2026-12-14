/* eslint-disable import/prefer-default-export */
import { createPlayer } from './player-ui';

export const simultaneousPlaybackDisallowed = () => {
  return document.cookie.indexOf('disallowSimultaneousAudioPlayback=yes') > -1;
};

/**
 * @param {number} value
 */
const padSingleDigits = value => (value < 10 ? `0${value}` : value);

/**
 * @param {number} value
 */
const formatMilliseconds = value => {
  const roundedValue = Math.floor(value * 1000);
  if (roundedValue < 10) {
    return `00${roundedValue}`;
  }
  if (roundedValue < 100) {
    return `0${roundedValue}`;
  }
  return roundedValue;
};

/**
 * @param {number} duration
 * @param {string} showMilliseconds
 */
export const formatAudioDuration = (duration, showMilliseconds) => {
  if (duration === Infinity || isNaN(duration)) {
    return `?:?`;
  }
  const minutes = Math.floor(duration / 60);
  const seconds = Math.floor(duration % 60);
  const milliseconds = duration - Math.floor(duration);
  if (showMilliseconds === 'true' || showMilliseconds === true) {
    return `${minutes}:${padSingleDigits(seconds)}.${formatMilliseconds(milliseconds)}`;
  } else {
    return `${minutes}:${padSingleDigits(seconds)}`;
  }
};

export const stopAllPlayers = () => {
  const players = [...document.getElementsByClassName('bw-player')];
  players.forEach(player => {
    [...player.getElementsByTagName('audio')].forEach(audioElement => {
      audioElement.pause();
    });
  });
};

export const stopAllPlayersInContainer = container => {
  const players = [...container.getElementsByClassName('bw-player')];
  players.forEach(player => {
    [...player.getElementsByTagName('audio')].forEach(audioElement => {
      audioElement.pause();
    });
  });
};

export const makeSoundPlayers = container => {
  const players = [...container.getElementsByClassName('bw-player')];
  players.forEach(createPlayer);
};

/**
 * @param {HTMLAudioElement} audioElement
 * @param {number} timeInSeconds
 *
 * Starts playback at the desired time, including when the metadata is still loading.
 */
export const playAtTime = (audioElement, timeInSeconds) => {
  if (audioElement.error) audioElement.load();
  audioElement.currentTime = timeInSeconds;
  if (simultaneousPlaybackDisallowed()) {
    stopAllPlayers();
  }
  return audioElement.play();
};

export const getAudioElementDurationOrDurationProperty = (
  audioElement,
  parentNode
) => {
  if (parentNode.dataset.duration !== undefined) {
    return parseFloat(parentNode.dataset.duration, 10); // Prioritize duraiton provided from database
  }
  if (audioElement.readyState > 0) {
    return audioElement.duration;
  }
  return 0;
};

export const rulerFrequencyMapping = [];
var y_min = Math.log(100.0) / Math.LN10; // See utils.audioprocessing.processing.SpectrogramImage as this must match
var y_max = Math.log(22050.0) / Math.LN10;
for (var y = 500; y >= 0; y--)
  rulerFrequencyMapping.push(
    Math.pow(10.0, y_min + (y / 500.0) * (y_max - y_min))
  );
