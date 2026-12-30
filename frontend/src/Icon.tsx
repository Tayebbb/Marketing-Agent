const paths = {
  search: "M7 12A5 5 0 1 0 7 2a5 5 0 0 0 0 10Zm3.6-1.4L14 14",
  back: "M10 3 5 8l5 5",
  next: "m6 3 5 5-5 5",
  close: "m4 4 8 8m0-8-8 8",
  good: "m3 8.5 3.2 3.2L13 5",
  warn: "M8 2 14.5 13.5h-13L8 2Zm0 4.5v3.2m0 1.6v.2",
  bad: "M8 14A6 6 0 1 0 8 2a6 6 0 0 0 0 12ZM3.8 3.8l8.4 8.4",
  quiet: "M4 8h8",
  play: "M5 3.5v9l7.5-4.5L5 3.5Z",
};

export type IconName = keyof typeof paths;

export const Icon = ({ name }: { name: IconName }) => (
  <svg className="icon" viewBox="0 0 16 16" aria-hidden="true">
    <path d={paths[name]} />
  </svg>
);
