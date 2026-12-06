"""Optional application email is a scoped deterministic edit, not an AI rewrite."""
from io import BytesIO

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from fastapi.testclient import TestClient

from app import main
from app.engine import edit_docx, validate_application_email


def resume():
    doc = Document()
    doc.add_paragraph('ALEX MORGAN')
    p = doc.add_paragraph()
    p.add_run('Dallas | ').bold = True
    p.add_run('alex@').italic = True
    p.add_run('example.com').italic = True
    p.add_run(' | 555-0100').bold = True
    doc.add_paragraph('SUMMARY')
    doc.add_paragraph('Backend engineer building reliable Java REST APIs.')
    doc.add_paragraph('EXPERIENCE')
    doc.add_paragraph('Built Java APIs and supported production payment workflows.', style='List Bullet')
    doc.add_paragraph('REFERENCES')
    doc.add_paragraph('Reference: someone@example.net')
    return doc


def test_contact_email_preserves_runs_and_unrelated_addresses(tmp_path):
    doc = resume()
    source, dest = tmp_path/'source.docx', tmp_path/'out.docx'
    doc.save(source)
    original = source.read_bytes()
    edit_docx(source, dest, {}, application_email='jobs+2026@example.org')
    got = Document(dest)
    p = got.paragraphs[1]
    assert p.text == 'Dallas | jobs+2026@example.org | 555-0100'
    assert p.runs[0].bold and p.runs[1].italic and p.runs[-1].bold
    assert len(p.runs) == 4
    assert got.paragraphs[-1].text == 'Reference: someone@example.net'
    assert source.read_bytes() == original
    edit_docx(source, dest, {})
    assert Document(dest).paragraphs[1].text == 'Dallas | alex@example.com | 555-0100'


def test_header_email_link_text_and_target_updated(tmp_path):
    doc = Document()
    p = doc.sections[0].header.paragraphs[0]
    p.add_run('ALEX MORGAN')
    p.add_run().add_tab()
    rel = p.part.relate_to('mailto:alex@example.com', RT.HYPERLINK, is_external=True)
    link = OxmlElement('w:hyperlink')
    link.set(qn('r:id'), rel)
    run = OxmlElement('w:r')
    t = OxmlElement('w:t')
    t.text = 'alex@example.com'
    run.append(t)
    link.append(run)
    p._p.append(link)
    doc.add_paragraph('SUMMARY')
    doc.add_paragraph('Backend engineer building reliable Java REST APIs.')
    source, dest = tmp_path/'header.docx', tmp_path/'out.docx'
    doc.save(source)
    edit_docx(source, dest, {}, application_email='new+jobs@example.org')
    got = Document(dest).sections[0].header.paragraphs[0]
    links = got._p.xpath('.//w:hyperlink')
    assert len(links) == 1
    assert links[0].xpath('.//w:t')[0].text == 'new+jobs@example.org'
    assert got.part.rels[links[0].get(qn('r:id'))].target_ref == 'mailto:new+jobs@example.org'
    assert not any(r.is_external and r.target_ref == 'mailto:alex@example.com'
                   for r in got.part.rels.values())


@pytest.mark.parametrize('value', ['bad', 'a@example', 'a@bad-.com', 'a..b@example.com', 'one@x.com, two@y.com'])
def test_invalid_email_rejected(value):
    with pytest.raises(ValueError, match='valid application email'):
        validate_application_email(value)


def test_ambiguous_contact_block_rejected_without_changing_document(tmp_path):
    doc = resume()
    doc.paragraphs[1].add_run(' | second@example.com')
    source, dest = tmp_path/'source.docx', tmp_path/'out.docx'
    doc.save(source)
    with pytest.raises(ValueError, match='single existing contact email'):
        edit_docx(source, dest, {}, application_email='new@example.org')
    assert not dest.exists()


def test_resume_and_cover_letter_exports_share_email_even_without_ai_edits(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'SESSIONS', tmp_path)
    monkeypatch.delenv('RESUMEFIT_REQUIRE_AUTH', raising=False)
    monkeypatch.delenv('RESUMEFIT_ACCESS_PASSWORD', raising=False)
    raw = BytesIO()
    resume().save(raw)
    captured = {}
    def fake_generate(text, jd, company, role):
        captured['text'] = text
        return 'Dear Hiring Team,\n\nI build reliable backend APIs for payment systems.\n\nSincerely,\nALEX MORGAN'
    monkeypatch.setattr(main, 'generate_cover_letter', fake_generate)
    with TestClient(main.app) as client:
        uploaded = client.post('/api/analyze', data={'application_email':'jobs@example.org'},
            files={'file':('resume.docx',raw.getvalue(),'application/vnd.openxmlformats-officedocument.wordprocessingml.document')})
        assert uploaded.status_code == 200, uploaded.text
        data = uploaded.json()
        assert data['original_contact_email'] == 'alex@example.com'
        assert data['application_email'] == 'jobs@example.org'
        payload = {'session_id':data['session_id'],'lines':[],'output_format':'docx'}
        out = client.post('/api/export',json=payload)
        assert out.status_code == 200, out.text
        text = '\n'.join(p.text for p in Document(BytesIO(out.content)).paragraphs)
        assert 'jobs@example.org' in text and 'alex@example.com' not in text
        assert 'someone@example.net' in text
        # Capture the actual Word document passed into PDF conversion.
        def fake_pdf(source, dest):
            captured['preview'] = '\n'.join(p.text for p in Document(source).paragraphs)
            dest.write_bytes(b'%PDF-1.4')
            return dest
        monkeypatch.setattr(main,'_pdf_for_docx',fake_pdf)
        preview = client.post('/api/preview-tailored', json=payload)
        assert preview.status_code == 200
        assert 'jobs@example.org' in captured['preview']
        draft = client.post('/api/cover-letter',json={
            'session_id':data['session_id'],'jd':'Build and maintain secure Java backend payment APIs and related services.'})
        assert draft.status_code == 200, draft.text
        assert draft.json()['application_email'] == 'jobs@example.org'
        assert 'jobs@example.org' in captured['text']
        letter = client.post('/api/cover-letter/export',json={
            'session_id':data['session_id'],'letter_text':draft.json()['letter_text'],'output_format':'docx'})
        assert letter.status_code == 200, letter.text
        letter_text = '\n'.join(p.text for p in Document(BytesIO(letter.content)).paragraphs)
        assert 'jobs@example.org' in letter_text
        assert 'alex@example.com' not in letter_text
        assert (tmp_path/data['session_id']/'source.docx').read_bytes() == raw.getvalue()
