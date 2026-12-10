const readline = require("node:readline");
const { createScheduler, createWorker } = require("tesseract.js");
const language = require("@tesseract.js-data/tur");

async function main() {
    const scheduler = createScheduler();
    try {
        for (let index = 0; index < 2; index++) {
            const worker = await createWorker("tur", 1, {
                langPath: language.langPath,
                gzip: language.gzip,
                cacheMethod: "none",
            });
            scheduler.addWorker(worker);
        }
        const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
        for await (const request of input) {
            try {
                const files = JSON.parse(request);
                const results = await Promise.allSettled(files.map(file => scheduler.addJob("recognize", file)));
                process.stdout.write(JSON.stringify(results.map(result => result.status === "fulfilled"
                    ? { text: result.value.data.text, confidence: result.value.data.confidence }
                    : null)) + "\n");
            } catch (error) {
                process.stderr.write(String(error) + "\n");
                process.stdout.write("null\n");
            }
        }
    } finally {
        await scheduler.terminate();
    }
}

main().catch(error => {
    process.stderr.write(String(error) + "\n");
    process.exitCode = 1;
});
