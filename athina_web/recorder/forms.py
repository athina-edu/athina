from django import forms
from django.utils import timezone

from .models import RecorderSettings


class RecorderSettingsForm(forms.ModelForm):
    class Meta:
        model = RecorderSettings
        fields = ('enabled', 'required', 'ai_policy', 'final_grades_on', 'retention_months')
        widgets = {
            'ai_policy': forms.Select(attrs={'class': 'form-control'}),
            'final_grades_on': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'},
                                               format='%Y-%m-%d'),
            'retention_months': forms.NumberInput(attrs={'class': 'form-control',
                                                         'min': 1, 'max': 84}),
        }
        labels = {'enabled': 'Record how code is written for this assignment',
                  'required': 'Require a recording for a grade',
                  'ai_policy': 'AI policy', 'final_grades_on': 'Final grades recorded on',
                  'retention_months': 'Delete logs this many months after final grades'}
        help_texts = {
            'enabled': 'Records edits, pastes and terminal commands in the assignment folder, for '
                       'students who install the VS Code extension and sign in. What is recorded never '
                       'changes a grade. Turning it off stops new recording; existing logs stay until '
                       'their deletion date.',
            'required': 'Work is not graded until Athina has recorded the student editing a file for '
                        'this assignment. Until then, every push gets an alert with the setup steps, '
                        'and the repository email says so too. In a group, one member\'s recording is '
                        'enough. You can exempt a student on their Coding process page.',
            'ai_policy': 'A statement only: students see it in the recording notice, and you see it '
                         'beside the results. It does not block AI tools or change what is recorded '
                         'or flagged.',
            'final_grades_on': 'Filled in from the course\'s last day, if that is set. Recording '
                               'stops after this date.'}

    def clean(self):
        data = super().clean()
        if data.get('required') and not data.get('enabled'):
            self.add_error('required', 'Students can only be required to record while recording is '
                                       'on. Tick the box above too, or untick this one.')
        ends = data.get('final_grades_on')
        if data.get('enabled') and ends and ends < timezone.localdate():
            self.add_error('final_grades_on', 'This date has passed, so nothing could be recorded. '
                                              'Check the year, or turn recording off above.')
        return data

    def clean_retention_months(self):
        value = self.cleaned_data['retention_months']
        if not 1 <= value <= 84:
            raise forms.ValidationError('Choose between 1 and 84 months.')
        return value


class GitLabAppForm(forms.Form):
    client_id = forms.CharField(max_length=255, required=False, label='Application ID',
                                widget=forms.TextInput(attrs={'class': 'form-control',
                                                              'autocomplete': 'off'}))
    client_secret = forms.CharField(
        max_length=255, required=False, label='Secret',
        widget=forms.PasswordInput(attrs={'class': 'form-control', 'autocomplete': 'off',
                                          'placeholder': 'unchanged if left empty'}))
    git_access = forms.BooleanField(
        required=False, label='Students can clone and push from VS Code',
        help_text='Tick this only after ticking write_repository for the application in GitLab. '
                  'Otherwise GitLab refuses the sign-in from the Athina extension.')
