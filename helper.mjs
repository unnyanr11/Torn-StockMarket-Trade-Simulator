import { registerHooks } from 'node:module';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

// Torn Helper uses Vite's extensionless TypeScript imports.
registerHooks({
  resolve(specifier, context, next) {
    try {
      return next(specifier, context);
    } catch (error) {
      if (error.code !== 'ERR_MODULE_NOT_FOUND' || !specifier.startsWith('.')) throw error;
      return next(specifier + '.ts', context);
    }
  },
});

const path = resolve(process.argv[2], 'src/lib/stock-target-signal.ts');
const { stockTargetSignal } = await import(pathToFileURL(path).href);
const { quotes, forecasts, plans, now, horizon } = JSON.parse(readFileSync(0, 'utf8'));
const decisions = {};
for (const quote of quotes) {
  const id = quote.stock_id;
  decisions[id] = stockTargetSignal(
    forecasts[id], Number(quote.price), quote.at, horizon / 60, now, plans[id], quote,
  );
}
process.stdout.write(JSON.stringify(decisions));
