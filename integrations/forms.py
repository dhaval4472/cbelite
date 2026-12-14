from django import forms

from integrations.models import CalendarEventLink

INPUT = 'w-full h-10 px-3 rounded-md border border-line-strong bg-white text-sm text-ink placeholder:text-slate-400 focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'
TEXTAREA = 'w-full px-3 py-2 rounded-md border border-line-strong bg-white text-sm text-ink focus:border-accent focus:ring-1 focus:ring-accent focus:outline-none'


class CalendarEventForm(forms.ModelForm):
    """Edit an imported Google Calendar event. Portal-generated events are read-only."""

    class Meta:
        model = CalendarEventLink
        fields = ['title', 'description', 'location', 'start', 'end']
        widgets = {
            'title': forms.TextInput(attrs={'class': INPUT}),
            'description': forms.Textarea(attrs={'class': TEXTAREA, 'rows': 4}),
            'location': forms.TextInput(attrs={'class': INPUT}),
            'start': forms.DateTimeInput(
                format='%Y-%m-%dT%H:%M',
                attrs={'class': INPUT, 'type': 'datetime-local'},
            ),
            'end': forms.DateTimeInput(
                format='%Y-%m-%dT%H:%M',
                attrs={'class': INPUT, 'type': 'datetime-local'},
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ('start', 'end'):
            self.fields[field].input_formats = [
                '%Y-%m-%dT%H:%M', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%d %H:%M',
            ]

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('start'), cleaned.get('end')
        if start and end and end <= start:
            self.add_error('end', 'The end must be after the start.')
        return cleaned
