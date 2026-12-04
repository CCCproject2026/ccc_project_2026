ALTER TABLE "ResponseRecord" ADD COLUMN "fallEventKey" VARCHAR(192);

CREATE UNIQUE INDEX "ResponseRecord_fallEventKey_key" ON "ResponseRecord"("fallEventKey");
