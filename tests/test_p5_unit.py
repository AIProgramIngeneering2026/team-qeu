"""P5: isolated tests for the domain core; Arrange, Act, Assert."""
import unittest
from unittest.mock import Mock

from task_service import CalculatorTool, Job, Registry, TextTool, ToolResult
from task_service.dispatcher import Dispatcher
from task_service.errors import InvalidParams, InvalidStateTransition, UnknownOperation


class JobTests(unittest.TestCase):
    def test_job_transition_for_each_state_matches_contract(self):
        allowed = {('created', 'running'), ('running', 'done'), ('running', 'failed')}
        for state in ('created', 'running', 'done', 'failed'):
            for target in ('running', 'done', 'failed'):
                with self.subTest(state=state, target=target):
                    # Arrange
                    job = Job('example', {})
                    if state != 'created':
                        job.start()
                    if state == 'done':
                        job.succeed({'value': 1})
                    elif state == 'failed':
                        job.fail({'code': 'X', 'message': 'failure'})
                    actions = {'running': job.start,
                               'done': lambda: job.succeed({'value': 2}),
                               'failed': lambda: job.fail({'code': 'Y', 'message': 'failure'})}
                    before = (job.status, job.result, job.error, job.updated_at)
                    # Act / Assert
                    if (state, target) in allowed:
                        actions[target]()
                        self.assertEqual(target, job.status)
                        self.assertEqual({'value': 2} if target == 'done' else None, job.result)
                        self.assertEqual({'code': 'Y', 'message': 'failure'} if target == 'failed' else None, job.error)
                    else:
                        with self.assertRaises(InvalidStateTransition) as error:
                            actions[target]()
                        self.assertEqual('INVALID_STATE_TRANSITION', error.exception.code)
                        self.assertEqual(before, (job.status, job.result, job.error, job.updated_at))


class RegistryTests(unittest.TestCase):
    def test_registry_registered_operation_returns_same_tool(self):
        registry = Registry()
        tool = Mock()
        registry.register('example', tool)
        actual = registry.get('example')
        self.assertIs(tool, actual)

    def test_registry_empty_or_duplicate_operation_rejects_registration(self):
        registry = Registry()
        original = Mock()
        registry.register('example', original)
        for name in ('', 'example'):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    registry.register(name, Mock())
                self.assertIs(original, registry.get('example'))

    def test_registry_unknown_operation_raises_domain_error(self):
        registry = Registry()
        with self.assertRaises(UnknownOperation) as error:
            registry.get('missing')
        self.assertEqual('UNKNOWN_OPERATION', error.exception.code)


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.registry = Registry()
        self.tool = Mock()
        self.registry.register('example', self.tool)
        self.dispatcher = Dispatcher(self.registry)

    def test_dispatcher_valid_result_completes_job_once(self):
        job = Job('example', {'x': 1})
        self.tool.execute.return_value = ToolResult.success(7)
        states = []
        started = Mock(side_effect=lambda current: states.append(current.status))
        actual = self.dispatcher.run(job, on_started=started)
        self.assertIs(job, actual)
        self.assertEqual(['running'], states)
        started.assert_called_once_with(job)
        self.tool.execute.assert_called_once_with({'x': 1})
        self.assertEqual(('done', {'value': 7}, None), (job.status, job.result, job.error))

    def test_dispatcher_tool_exception_or_invalid_result_fails_job(self):
        for outcome in ('exception', 'invalid_result'):
            with self.subTest(outcome=outcome):
                job = Job('example', {})
                self.tool.reset_mock(side_effect=True, return_value=True)
                if outcome == 'exception':
                    self.tool.execute.side_effect = TimeoutError('private detail')
                else:
                    self.tool.execute.return_value = {'value': 7}
                actual = self.dispatcher.run(job)
                self.tool.execute.assert_called_once_with({})
                self.assertEqual('failed', actual.status)
                self.assertIsNone(actual.result)
                self.assertEqual({'code': 'TOOL_EXECUTION_FAILED', 'message': 'Tool execution failed'}, actual.error)

    def test_dispatcher_tool_failure_preserves_domain_error(self):
        job = Job('example', {})
        self.tool.execute.return_value = ToolResult.failure('X', 'expected failure')
        actual = self.dispatcher.run(job)
        self.assertEqual('failed', actual.status)
        self.assertEqual({'code': 'X', 'message': 'expected failure'}, actual.error)
        self.assertIsNone(actual.result)

    def test_dispatcher_unknown_operation_leaves_job_created(self):
        job = Job('missing', {})
        with self.assertRaises(UnknownOperation):
            self.dispatcher.run(job)
        self.assertEqual('created', job.status)
        self.tool.execute.assert_not_called()


class ToolTests(unittest.TestCase):
    def test_calculator_invalid_parameters_raise_invalid_params(self):
        cases = [({'b': 1}, 'params.a'), ({'a': 1}, 'params.b'),
                 ({'a': True, 'b': 1}, 'params.a'), ({'a': '1', 'b': 1}, 'params.a'),
                 ({'a': float('nan'), 'b': 1}, 'params.a'),
                 ({'a': 1, 'b': float('inf')}, 'params.b'),
                 ({'a': 1, 'b': 1, 'c': 0}, 'params.c'),
                 ({'a': 1, 'b': -0.0}, 'params.b')]
        tool = CalculatorTool('calculator.divide')
        for params, field in cases:
            with self.subTest(params=params):
                with self.assertRaises(InvalidParams) as error:
                    tool.execute(params)
                self.assertEqual('INVALID_PARAMS', error.exception.code)
                self.assertEqual(field, error.exception.field)

    def test_calculator_finite_inputs_overflow_returns_failure(self):
        tool = CalculatorTool('calculator.multiply')
        result = tool.execute({'a': 1e308, 'b': 1e308})
        self.assertFalse(result.ok)
        self.assertEqual('CALCULATION_FAILED', result.error['code'])
        self.assertIsNone(result.output)

    def test_text_boundary_lengths_and_unicode_return_expected_output(self):
        for value in ('Я', 'Я' * 10_000, 'ПрИвЕт'):
            with self.subTest(length=len(value)):
                tool = TextTool('text.lowercase')
                result = tool.execute({'text': value})
                self.assertTrue(result.ok)
                self.assertEqual({'value': value.lower()}, result.output)

    def test_text_invalid_parameters_raise_invalid_params(self):
        tool = TextTool('text.uppercase')
        for params, field in [({}, 'params.text'), ({'text': ''}, 'params.text'),
                              ({'text': 3}, 'params.text'), ({'text': 'x' * 10_001}, 'params.text'),
                              ({'text': 'ok', 'extra': 1}, 'params.extra')]:
            with self.subTest(field=field, length=len(str(params))):
                with self.assertRaises(InvalidParams) as error:
                    tool.execute(params)
                self.assertEqual(field, error.exception.field)

    def test_tools_unsupported_operation_rejects_construction(self):
        for cls in (CalculatorTool, TextTool):
            with self.subTest(tool=cls.__name__):
                with self.assertRaises(ValueError):
                    cls('unsupported')
