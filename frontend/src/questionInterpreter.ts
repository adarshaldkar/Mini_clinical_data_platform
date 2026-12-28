/** A deliberately bounded question grammar. A match must consume the whole question. */
export interface QuestionVocabulary {
  conditions: Record<string, string>
  verified_ingredients: string[]
  labs: Record<string, { name: string; default_unit?: string }>
}

export interface InterpretedQuestion {
  conditionCode: string
  genericDrug: string
  labCode: string
  labUnit: string
  labOp: string
  labValue: string
  minAge: string
  temporalRule: string
}

export function interpretClinicalQuestion(raw: string, vocabulary: QuestionVocabulary | null): InterpretedQuestion | null {
  if (!vocabulary || raw.length > 500) return null
  const text = raw.toLowerCase().trim().replace(/[?.]$/, '').replace(/\s+/g, ' ')
  const result: InterpretedQuestion = { conditionCode: '', genericDrug: '', labCode: '', labUnit: '', labOp: '>', labValue: '', minAge: '', temporalRule: 'any' }
  const lookupCondition = (value: string): string | null => {
    const matches = Object.entries(vocabulary.conditions).filter(([code, label]) => value === code.toLowerCase() || value === label.toLowerCase())
    return matches.length === 1 ? matches[0][0] : null
  }
  const lookupDrug = (value: string): string | null => {
    const matches = vocabulary.verified_ingredients.filter((name) => name.toLowerCase() === value)
    return matches.length === 1 ? matches[0] : null
  }
  const combined = text.match(/^how many patients (?:have|with|are diagnosed with) (.+?) and (?:take|are taking|are on) (.+)$/)
  if (combined) {
    const condition = lookupCondition(combined[1]); const drug = lookupDrug(combined[2])
    if (!condition || !drug) return null
    return { ...result, conditionCode: condition, genericDrug: drug }
  }
  const condition = text.match(/^how many patients (?:have|with|are diagnosed with) (.+)$/)
  if (condition) {
    const code = lookupCondition(condition[1])
    if (code) return { ...result, conditionCode: code }
  }
  const drug = text.match(/^how many patients (?:take|are taking|are on) (.+)$/)
  if (drug) {
    const ingredient = lookupDrug(drug[1])
    return ingredient ? { ...result, genericDrug: ingredient } : null
  }
  // Explicit code and unit are required: no clinical units are inferred.
  const lab = text.match(/^how many patients (?:have|with) lab ([a-z0-9-]+) (above|below|at least|at most|equal to) ([0-9]+(?:\.[0-9]+)?) ([a-z0-9%/\[\].-]+)$/)
  if (lab) {
    const code = Object.keys(vocabulary.labs).find((candidate) => candidate.toLowerCase() === lab[1])
    if (!code) return null
    const operators: Record<string, string> = { above: '>', below: '<', 'at least': '>=', 'at most': '<=', 'equal to': '=' }
    return { ...result, labCode: code, labOp: operators[lab[2]], labValue: lab[3], labUnit: lab[4] }
  }
  return null
}
