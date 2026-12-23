type Env = Record<string, string | undefined>;
const names = (env: Env) => Object.keys(env).filter(key => /^(LANG|LANGUAGE|LC_.*)$/.test(key));

export const withoutLocale = (env: Env): Env => ({ ...env, ...Object.fromEntries(names(env).map(key => [key, undefined])) });
export const unsetLocale = () => names(process.env).flatMap(key => ["-u", key]);
