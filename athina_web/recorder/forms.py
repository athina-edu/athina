from django import forms

from .models import RecorderSettings


class RecorderSettingsForm(forms.ModelForm):
    class Meta:
        model = RecorderSettings
        fields = ('enabled', 'ai_policy', 'final_grades_on', 'retention_months')
        widgets = {
            'ai_policy': forms.Select(attrs={'class': 'form-control'}),
            'final_grades_on': forms.DateInput(attrs={'type': 'date', 'class': 'form-control'},
                                               format='%Y-%m-%d'),
            'retention_months': forms.NumberInput(attrs={'class': 'form-control',
                                                         'min': 1, 'max': 84}),
        }
        labels = {'enabled': 'Record how code is written for this assignment',
                  'ai_policy': 'AI policy', 'final_grades_on': 'Final grades recorded on',
                  'retention_months': 'Delete logs this many months after final grades'}
        help_texts = {
            'enabled': 'Records edits, pastes and terminal commands in the assignment folder, for '
                       'students who install the VS Code extension and sign in. It never changes a '
                       'grade, and work is graded even if a student does not use it. Turning it off '
                       'stops new recording; existing logs stay until their deletion date.',
            'ai_policy': 'A statement only: students see it in the recording notice, and you see it '
                         'beside the results. It does not block AI tools or change what is recorded '
                         'or flagged.',
            'final_grades_on': 'Filled in from the course\'s last day, if that is set. Recording '
                               'stops after this date.'}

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
