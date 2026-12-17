from django import forms


class MultipleFileInput(forms.ClearableFileInput):
    """Input de archivo que permite seleccionar varios PDFs"""

    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """Campo que analiza **todos** los archivos recibidos

    El widget manda una lista y ``FileField`` solo sabe de un archivo, así que
    se analiza uno por uno. El resultado en ``cleaned_data`` es una lista
    (vacía si no se subió nada).
    """

    def clean(self, data, initial=None):
        if data in (None, "", [], ()):
            return []
        if not isinstance(data, (list, tuple)):
            data = [data]
        return [super(MultipleFileField, self).clean(item, initial) for item in data]


class NewDocumentForm(forms.Form):
    """**Clase encargada de generar de forma dinámica el formulario
    que permite cargar nuevos documentos al corpus**

    *Atributos*

    * VARIANTS: Lista de variantes disponibles con el formato ``(KEY, VALUE)``
        :type: list
    * nombre: Objeto de django forms que renderea un elemento input de html
        :type: ``form.CharField``
    * csv: Objeto de django forms que renderea un elemento input de html
        :type: ``form.FileField``
    * pdf: Objeto de django forms que renderea un elemento input de html
        :type: ``form.FileField``
    """

    nombre = forms.CharField(
        label="Nombre",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Nombre del documento"}
        ),
    )
    csv = forms.FileField(label="CSV")
    pdf = forms.FileField(label="PDF")


class AddDocumentDataForm(forms.Form):
    """**Clase encargada de generar de forma dinámica el formulario que
    permite agregar nuevos renglones a un documento particular del
    corpus**

    *Atributos*

    * csv: Objeto de django forms que renderea un elemento input de html
        :type: ``form.FileField``
    """

    csv = forms.FileField(label="CSV")


class RestoreDocumentForm(forms.Form):
    """**Clase encargada de generar el formulario que restaura el corpus
    desde un respaldo**

    *Atributos*

    * csv: el respaldo completo, exactamente un archivo
        :type: ``forms.FileField``
    * pdfs: los PDF de portada que el respaldo referencia por nombre
        :type: ``MultipleFileField``
    """

    csv = forms.FileField(label="Respaldo (CSV)")
    pdfs = MultipleFileField(
        label="Archivos PDF",
        required=False,
        widget=MultipleFileInput(
            attrs={"multiple": True, "accept": ".pdf", "class": "form-control-file"}
        ),
    )


class DocumentEditForm(forms.Form):
    """**Clase encargada de generar de forma dinámica el formulario que
    permite modificar el nombre y el PDF de un documento existente**

    *Atributos*

    * placeholder: Variable que modifica el placeholder del input para el nuevo
    nombre del documento
        :type: str
    * nombre: Objeto de django forms que renderea un elemento input de html
        :type: ``form.CharField``
    * pdf: Objeto de django forms que renderea un elemento input de html
        :type: ``form.FileField``
    """

    placeholder = "Ingresa el nuevo nombre del documento"
    nombre = forms.CharField(
        label="Nombre",
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": placeholder}
        ),
        required=False,
    )
    pdf = forms.FileField(label="PDF", required=False)
