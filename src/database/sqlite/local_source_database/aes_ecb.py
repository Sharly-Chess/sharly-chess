from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import padding


class AesEcb:
    """A utility class for simple AES-ECB encryption/decryption."""

    @classmethod
    def _cipher(
        cls,
        key: str,
    ) -> Cipher:
        return Cipher(
            algorithms.AES(key=key.encode('utf-8')),
            modes.ECB(),
            backend=default_backend(),
        )

    @classmethod
    def decrypt_file(
        cls,
        input_encrypted_file: Path,
        output_decrypted_file: Path,
        key: str,
    ) -> None:
        with open(input_encrypted_file, 'rb') as file:
            ciphertext = file.read()

        decryptor = cls._cipher(key).decryptor()
        decrypted_data = decryptor.update(ciphertext) + decryptor.finalize()

        unpadder = padding.PKCS7(128).unpadder()
        unpadded_data = unpadder.update(decrypted_data) + unpadder.finalize()

        with open(output_decrypted_file, 'wb') as file:
            file.write(unpadded_data)
