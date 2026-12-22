import { describe, expect, it } from 'vitest';
import { pageLocation } from './analytics';

const origin = 'https://shohamjac.github.io';

describe('pageLocation', () => {
  it('turns the hash route into a path under the site', () => {
    expect(pageLocation(origin, '/sha256fail/', '#/')).toBe(`${origin}/sha256fail/`);
    expect(pageLocation(origin, '/sha256fail/', '#/rules')).toBe(`${origin}/sha256fail/rules`);
  });

  it('ignores a trailing index.html', () => {
    expect(pageLocation(origin, '/sha256fail/index.html', '#/submit')).toBe(`${origin}/sha256fail/submit`);
  });

  it('works at a domain root', () => {
    expect(pageLocation('https://example.org', '/', '#/bitcoin')).toBe('https://example.org/bitcoin');
    expect(pageLocation('https://example.org', '/', '#/')).toBe('https://example.org/');
  });
});
