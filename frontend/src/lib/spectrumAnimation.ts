export interface PlaybackAnimation {
  setPlaying(playing: boolean): void;
  setHidden(hidden: boolean): void;
  destroy(): void;
}

type RequestFrame = (callback: () => void) => number;
type CancelFrame = (handle: number) => void;

export function createPlaybackAnimation(
  draw: () => void,
  requestFrame: RequestFrame = (callback) => window.requestAnimationFrame(callback),
  cancelFrame: CancelFrame = (handle) => window.cancelAnimationFrame(handle),
): PlaybackAnimation {
  let playing = false;
  let hidden = false;
  let destroyed = false;
  let frame: number | null = null;

  function active(): boolean {
    return playing && !hidden && !destroyed;
  }

  function sync(): void {
    if (frame !== null && !active()) {
      cancelFrame(frame);
      frame = null;
    }
    if (frame === null && active()) {
      frame = requestFrame(() => {
        frame = null;
        if (!active()) return;
        draw();
        sync();
      });
    }
  }

  return {
    setPlaying(value) {
      playing = value;
      sync();
    },
    setHidden(value) {
      hidden = value;
      sync();
    },
    destroy() {
      destroyed = true;
      sync();
    },
  };
}
