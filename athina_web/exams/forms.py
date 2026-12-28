import re

from django import forms

from .models import Bank, Exam, Override, Question
from .switches import SWITCHES

LOCAL = '%Y-%m-%dT%H:%M'


class _Styled:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault('class', 'form-check-input')
            elif isinstance(widget, forms.ClearableFileInput):
                widget.attrs.setdefault('class', 'form-control-file')
            else:
                widget.attrs.setdefault('class', 'form-control')
            if isinstance(field, forms.DateTimeField):
                field.widget = forms.DateTimeInput(
                    attrs={'type': 'datetime-local', 'class': 'form-control'}, format=LOCAL)
                field.input_formats = [LOCAL, '%Y-%m-%dT%H:%M:%S']
            elif isinstance(field, forms.DateField):
                field.widget = forms.DateInput(attrs={'type': 'date', 'class': 'form-control'},
                                               format='%Y-%m-%d')


class ExamForm(_Styled, forms.ModelForm):
    class Meta:
        model = Exam
        fields = ('name', 'kind', 'instructions', 'published', 'opens_at', 'closes_at',
                  'duration_minutes', 'attempts_allowed', 'shuffle_questions', 'shuffle_options',
                  'results_released', 'show_answers', 'random_checks', 'seb_config_key',
                  'final_grades_on', 'retention_months', 'media_days')
        widgets = {'instructions': forms.Textarea(attrs={'rows': 3})}
        help_texts = {'kind': 'Only the name students see. Both work the same way.',
                      'final_grades_on': 'Filled in from the course\'s last day, if that is set.'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        current = self.instance.switches
        for name, switch in SWITCHES.items():
            field = forms.BooleanField(required=False, label=switch.label, help_text=switch.help,
                                       initial=current.get(name, switch.default))
            field.widget.attrs['class'] = 'form-check-input'
            field.advice = switch.advice
            self.fields['on_' + name] = field

    def switch_fields(self):
        return [self['on_' + name] for name in SWITCHES]

    # Every field of Meta.fields once: (heading, fields).
    SECTIONS = (
        ('The basics', ('name', 'kind', 'instructions')),
        ('When and how long', ('published', 'opens_at', 'closes_at', 'duration_minutes',
                               'attempts_allowed')),
        ('Questions and results', ('shuffle_questions', 'shuffle_options', 'results_released',
                                   'show_answers')),
        ('How long records are kept', ('final_grades_on', 'retention_months', 'media_days')),
    )

    def sections(self):
        return [(title, [self[name] for name in names]) for title, names in self.SECTIONS]

    def monitoring_fields(self):
        return [self['random_checks'], self['seb_config_key']]

    def clean_seb_config_key(self):
        value = self.cleaned_data['seb_config_key'].strip().lower()
        if value and not re.fullmatch(r'[0-9a-f]{64}', value):
            raise forms.ValidationError('The Config Key is 64 characters, 0-9 and a-f.')
        return value

    def clean(self):
        data = super().clean()
        if data.get('opens_at') and data.get('closes_at') and data['closes_at'] <= data['opens_at']:
            self.add_error('closes_at', 'This must be after the opening time.')
        if data.get('closes_at') and data.get('final_grades_on') and \
                data['final_grades_on'] < data['closes_at'].date():
            self.add_error('final_grades_on', 'This cannot be before the exam closes.')
        for name, low, high in (('duration_minutes', 1, 1440), ('attempts_allowed', 1, 50),
                                ('random_checks', 0, 20), ('retention_months', 0, 84)):
            if data.get(name) is not None and not low <= data[name] <= high:
                self.add_error(name, 'Choose between %d and %d.' % (low, high))
        if data.get('on_seb') and not data.get('seb_config_key'):
            self.add_error('seb_config_key', 'Needed when Safe Exam Browser is required.')
        # Tick what a chosen switch depends on, rather than silently ignoring it.
        for name in reversed(SWITCHES):
            if data.get('on_' + name):
                for need in SWITCHES[name].needs:
                    data['on_' + need] = True
        return data

    def save(self, commit=True):
        self.instance.switches = {name: self.cleaned_data['on_' + name] for name in SWITCHES}
        return super().save(commit)


class BankForm(_Styled, forms.ModelForm):
    class Meta:
        model = Bank
        fields = ('name',)

    def clean_name(self):
        name, bank = self.cleaned_data['name'], self.instance
        if bank.course.question_banks.filter(name=name).exclude(pk=bank.pk).exists():
            raise forms.ValidationError('This course already has a bank with this name.')
        return name


class DrawForm(_Styled, forms.Form):
    """Attach a bank to an exam, or change how many questions come from it."""
    bank = forms.ModelChoiceField(Bank.objects.none(), label='Question bank',
                                  empty_label='Choose a bank')
    draw = forms.IntegerField(label='Questions each student gets', min_value=1, max_value=1000,
                              initial=5)

    def __init__(self, *args, banks, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['bank'].queryset = banks


OPTION_ROWS = 10


class QuestionForm(_Styled, forms.ModelForm):
    picture = forms.FileField(required=False, label='Picture')
    remove_picture = forms.BooleanField(required=False, label='Remove the current picture')

    class Meta:
        model = Question
        fields = ('kind', 'text', 'points', 'partial', 'pool', 'voided', 'image_alt')
        widgets = {'text': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, used, **kwargs):
        super().__init__(*args, **kwargs)
        self.used = used  # students have started: the paper's structure is fixed
        exam = self.instance.exam
        pools = exam.pools.filter(bank__isnull=True) if exam else None
        if pools:  # only exams from before there were banks have these
            self.fields['pool'].queryset = pools
            self.fields['pool'].empty_label = 'None: every student gets this question'
        else:
            del self.fields['pool']
        if exam is None:  # leaving out of the score is decided per exam
            del self.fields['voided']
        by_id = {o['id']: o for o in self.instance.options}
        for i in range(1, OPTION_ROWS + 1):
            option = by_id.get(i, {})
            self.fields['text_%d' % i] = forms.CharField(
                required=False, max_length=1000, initial=option.get('text', ''),
                widget=forms.TextInput(attrs={'class': 'form-control',
                                              'aria-label': 'Answer %d' % i}))
            self.fields['right_%d' % i] = forms.BooleanField(
                required=False, initial=option.get('correct', False),
                widget=forms.CheckboxInput(attrs={'aria-label': 'Answer %d is correct' % i}))
        if used:
            for name in {'kind', 'pool'} & set(self.fields):
                self.fields[name].disabled = True

    def option_rows(self):
        return [(self['text_%d' % i], self['right_%d' % i]) for i in range(1, OPTION_ROWS + 1)]

    def main_fields(self):
        return [f for f in self if not f.name.startswith(('text_', 'right_'))]

    def clean(self):
        data = super().clean()
        kind = data.get('kind')
        if kind == 'truefalse':
            # Row 1 is "True", row 2 is "False"; only the tick matters.
            options = [{'id': 1, 'text': 'True', 'correct': bool(data.get('right_1'))},
                       {'id': 2, 'text': 'False', 'correct': bool(data.get('right_2'))}]
        else:
            options = [{'id': i, 'text': data['text_%d' % i].strip(),
                        'correct': bool(data.get('right_%d' % i))}
                       for i in range(1, OPTION_ROWS + 1) if (data.get('text_%d' % i) or '').strip()]
        right = sum(o['correct'] for o in options)
        if len(options) < 2:
            raise forms.ValidationError('Give at least two answers.')
        if right == 0 or (kind != 'multiple' and right != 1):
            raise forms.ValidationError('Tick exactly one correct answer.' if kind != 'multiple'
                                        else 'Tick at least one correct answer.')
        if self.used and {o['id'] for o in options} != {o['id'] for o in self.instance.options}:
            raise forms.ValidationError('Students have started, so answers can be corrected but '
                                        'not added or removed. You can leave the question out of '
                                        'the score instead.')
        data['options'] = options
        if data.get('points') is not None and data['points'] < 0:
            self.add_error('points', 'Points cannot be negative.')
        if data.get('picture') and not data.get('image_alt'):
            self.add_error('image_alt', 'Describe the picture for students who cannot see it.')
        return data


class ImportForm(forms.Form):
    pasted = forms.CharField(label='Questions', widget=forms.Textarea(
        attrs={'class': 'form-control', 'rows': 14}))

    def clean_pasted(self):
        """[(text, [options])] from blocks separated by an empty line."""
        parsed = []
        blocks = re.split(r'\n\s*\n', self.cleaned_data['pasted'].replace('\r\n', '\n').strip())
        for number, block in enumerate(blocks, 1):
            text, options = [], []
            for line in block.split('\n'):
                mark = re.match(r'\s*([*-])\s+(.*\S)', line)
                if mark:
                    options.append({'id': len(options) + 1, 'text': mark[2][:1000],
                                    'correct': mark[1] == '*'})
                elif options:
                    raise forms.ValidationError('Question %d: every line after the first answer '
                                                'must start with * or -.' % number)
                else:
                    text.append(line)
            if not ''.join(text).strip() or not 2 <= len(options) <= OPTION_ROWS \
                    or not any(o['correct'] for o in options):
                raise forms.ValidationError('Question %d needs a text, 2 to %d answers, and at least '
                                            'one marked with *.' % (number, OPTION_ROWS))
            parsed.append(('\n'.join(text).strip(), options))
        return parsed


class OverrideForm(_Styled, forms.ModelForm):
    class Meta:
        model = Override
        fields = ('extra_minutes', 'extra_attempts', 'opens_at', 'closes_at')
        labels = {'extra_minutes': 'Extra time (minutes)', 'extra_attempts': 'Extra attempts',
                  'opens_at': 'Opens at, for this student', 'closes_at': 'Closes at, for this student'}

    CHOICES = [('', 'As for everyone'), ('on', 'On'), ('off', 'Off')]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, switch in SWITCHES.items():
            value = self.instance.switches.get(name)
            self.fields['set_' + name] = forms.ChoiceField(
                choices=self.CHOICES, required=False, label=switch.label,
                initial='' if value is None else 'on' if value else 'off',
                widget=forms.Select(attrs={'class': 'form-control form-control-sm'}))

    def clean(self):
        data = super().clean()
        if data.get('opens_at') and data.get('closes_at') and data['closes_at'] <= data['opens_at']:
            self.add_error('closes_at', 'This must be after the opening time.')
        if (data.get('extra_minutes') or 0) > 1440:
            self.add_error('extra_minutes', 'At most 1440 minutes.')
        return data

    def save(self, commit=True):
        self.instance.switches = {n: self.cleaned_data['set_' + n] == 'on' for n in SWITCHES
                                  if self.cleaned_data.get('set_' + n)}
        return super().save(commit)
