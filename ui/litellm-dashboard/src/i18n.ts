import i18next, { type BackendModule } from "i18next";
import { initReactI18next } from "react-i18next";

import zhCN from "./locales/zh-CN.json";

export const LANGUAGE_STORAGE_KEY = "litellm-ui-language";
export const ENGLISH_LANGUAGE = "en";
export const CHINESE_LANGUAGE = "zh-CN";

const lazyLocaleBackend: BackendModule = {
  type: "backend",
  init() {},
  read(language, _namespace, callback) {
    if (language.toLowerCase().startsWith(ENGLISH_LANGUAGE)) {
      import("./locales/en.json")
        .then((module) => callback(null, module.default))
        .catch((error: unknown) => callback(error instanceof Error ? error : new Error(String(error)), false));
      return;
    }
    callback(null, zhCN);
  },
};

const i18nextConfig = {
  resources: {
    "zh-CN": { translation: zhCN },
  },
  partialBundledLanguages: true,
  lng: CHINESE_LANGUAGE,
  fallbackLng: CHINESE_LANGUAGE,
  interpolation: { escapeValue: false },
  react: { useSuspense: false },
  nsSeparator: false as const,
};

void i18next.use(lazyLocaleBackend).use(initReactI18next).init(i18nextConfig);

export default i18next;
