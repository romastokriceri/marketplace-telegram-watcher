import { connectionKind, openIpInfoInSystemChrome } from "../src/browser.js";

const result = await openIpInfoInSystemChrome();
console.log(`IP: ${result.ip}`);
console.log(`ORG: ${result.org}`);
console.log(`CLASSIFICATION: ${connectionKind(result.org)}`);
