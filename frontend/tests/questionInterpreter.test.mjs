import { test } from 'node:test'
import assert from 'node:assert/strict'
import { interpretClinicalQuestion as parse } from '../src/questionInterpreter.ts'

const vocab = { conditions: { '59621000': 'Hypertension', '44054006': 'Type 2 Diabetes' }, verified_ingredients: ['metformin', 'lisinopril'], labs: { '4548-4': { name: 'HbA1c', default_unit: '%' } } }

test('parses independent and combined filters without losing criteria', () => {
  assert.equal(parse('How many patients have hypertension?', vocab)?.conditionCode, '59621000')
  assert.equal(parse('How many patients are taking metformin?', vocab)?.genericDrug, 'metformin')
  const combined = parse('How many patients have hypertension and take metformin?', vocab)
  assert.equal(combined?.conditionCode, '59621000')
  assert.equal(combined?.genericDrug, 'metformin')
})

test('keeps lab decimal, operator and unit exact', () => {
  const lab = parse('How many patients have lab 4548-4 at least 5.7 %?', vocab)
  assert.equal(lab?.labValue, '5.7')
  assert.equal(lab?.labOp, '>=')
  assert.equal(lab?.labUnit, '%')
  assert.equal(parse('How many patients have lab 4548-4 above 57 %?', vocab)?.labValue, '57')
})

test('rejects unknown terms, extra constraints, negation and missing units', () => {
  for (const input of [
    'How many patients have hypertension and take metformin after 2020?',
    'How many patients have hypertension without diabetes?',
    'How many patients have diabetes?',
    'How many patients take metformin or lisinopril?',
    'How many patients have lab 4548-4 above 5.7?',
    'How many patients have lab 4548-4 above 5.7 % after medication?',
  ]) assert.equal(parse(input, vocab), null, input)
})
