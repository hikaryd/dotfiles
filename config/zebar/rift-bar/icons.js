const svg = body =>
  `<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;

export const icons = {
  shield: svg('<path d="M8 1.8l5 1.9v3.8c0 3.1-2 5.4-5 6.7-3-1.3-5-3.6-5-6.7V3.7z"/>'),
  speaker: svg('<path d="M2.5 6.2h2.3L8 3.5v9L4.8 9.8H2.5z"/><path d="M10.5 6a3 3 0 010 4M12.3 4.2a5.5 5.5 0 010 7.6"/>'),
  muted: svg('<path d="M2.5 6.2h2.3L8 3.5v9L4.8 9.8H2.5z"/><path d="M10.8 6.3l3 3.4M13.8 6.3l-3 3.4"/>'),
  bell: svg('<path d="M4 11.5V7a4 4 0 018 0v4.5l1.2 1.3H2.8z"/><path d="M6.6 14a1.5 1.5 0 002.8 0"/>'),
  moon: svg('<path d="M13 9.6A5.5 5.5 0 016.4 3 5.5 5.5 0 1013 9.6z"/>'),
  // Arcs above the signal level are faded rather than dropped, so the icon keeps its shape.
  wifi: bars =>
    svg(
      `<circle cx="8" cy="13.2" r="0.9" fill="currentColor" stroke="none"/>${[
        'M5.9 11.1a3 3 0 014.2 0',
        'M3.8 9a6 6 0 018.4 0',
        'M1.6 6.8a9 9 0 0112.8 0',
      ]
        .map((d, i) => `<path d="${d}" opacity="${i < bars ? 1 : 0.3}"/>`)
        .join('')}`,
    ),
  bluetooth: svg('<path d="M4.5 5l7 6-3.5 3V2l3.5 3-7 6"/>'),
  battery: level =>
    svg(
      `<rect x="1.5" y="4.8" width="11.5" height="6.4" rx="1.6"/><path d="M14.7 7v2"/><rect x="3" y="6.3" width="${(8.5 * level) / 100}" height="3.4" rx="0.5" fill="currentColor" stroke="none"/>`,
    ),
};
